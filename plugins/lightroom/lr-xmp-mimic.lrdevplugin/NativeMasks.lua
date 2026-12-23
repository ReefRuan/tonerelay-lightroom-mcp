-- Native SDK operations. No keystrokes, file imports or controller slider writes.
local LrApplication = import 'LrApplication'
local LrApplicationView = import 'LrApplicationView'
local LrTasks = import 'LrTasks'
local Json = require 'Json'
local Safety = require 'Safety'
local UiContext = require 'UiContext'
local CopyPolicy = require 'CopyPolicy'
local Masks = {}
local fields = {}
for name in ('LocalExposure2012 LocalContrast2012 LocalHighlights2012 LocalShadows2012 LocalWhites2012 LocalBlacks2012 LocalClarity2012 LocalDehaze LocalTexture LocalSaturation LocalSharpness LocalLuminanceNoise LocalMoire LocalDefringe LocalTemperature LocalTint'):gmatch('%S+') do fields[name] = true end

local function canonical(value)
    if type(value) ~= 'table' then return Json.encode(value) end
    local keys, chunks = {}, {}
    for key in pairs(value) do keys[#keys + 1] = key end
    table.sort(keys, function(a, b) return tostring(a) < tostring(b) end)
    for _, key in ipairs(keys) do chunks[#chunks + 1] = Json.encode(tostring(key)) .. ':' .. canonical(value[key]) end
    return '{' .. table.concat(chunks, ',') .. '}'
end

local function token(photo, settings, cat)
    local LrMD5 = import 'LrMD5'
    return 'native-mask-md5-v1:' .. string.lower(LrMD5.digest(canonical({
        photo_uuid = photo:getRawMetadata('uuid'),
        catalog_identity = Safety.catalogIdentity(cat:getPath()), masks = settings.MaskGroupBasedCorrections or {} })))
end

local function nonempty(value, limit) return type(value) == 'string' and #value > 0 and #value <= limit end
local function validate(params)
    local allowed = {shapes=true,photo_uuid=true, action=true, mask_type=true, correction_id=true, settings=true, name=true,
        request_id=true, expected_token=true, expected_access_mode=true, expected_catalog_identity=true}
    for key in pairs(params) do if not allowed[key] then error('Unknown native-mask argument') end end
    if not nonempty(params.photo_uuid, 256) then error('photo_uuid required') end
    local action = params.action or 'inspect'
    if action ~= 'inspect' and action ~= 'create' and action ~= 'update' and action ~= 'recompute' then error('Invalid action') end
    if action ~= 'inspect' and (not nonempty(params.request_id, 128) or not nonempty(params.expected_token, 64)) then error('Token and request_id required') end
    if params.shapes and ((action~='create' and action~='update') or params.mask_type) then error('Invalid shapes action') end
    if action=='create' and params.correction_id then error('Cannot create over existing correction') end
    if action == 'create' and not params.shapes and params.mask_type ~= 'subject' and params.mask_type ~= 'sky' and params.mask_type ~= 'background' then error('Unsupported AI selection') end
    if action == 'update' and not nonempty(params.correction_id, 256) then error('correction_id required') end
    if params.name ~= nil and not nonempty(params.name, 256) then error('Invalid name') end
    local patch = params.settings or {}
    if type(patch) ~= 'table' then error('settings must be an object') end
    for key, value in pairs(patch) do
        if not fields[key] or type(value) ~= 'number' or value ~= value or math.abs(value) == math.huge then error('Invalid local setting') end
        if (key == 'LocalShadows2012' or key == 'LocalHighlights2012') and math.abs(value) > 1 then
            error(key .. ' requires native units -1..1 (e.g. 0.18, not 18)')
        end
    end
    if (action == 'inspect' or action == 'recompute') and (next(patch) or params.name ~= nil) then error('Action does not accept adjustments') end
    if action == 'update' and not next(patch) and params.name == nil and not params.shapes then error('Empty update') end
    return action
end

local function groups(settings) return settings.MaskGroupBasedCorrections or {} end
local function groupById(settings, id)
    local found
    for _, group in ipairs(groups(settings)) do
        if group.CorrectionSyncID == id then
            if found then error('Ambiguous correction_id') end
            found = group
        end
    end
    return found
end

-- Native geometry is experimental. Descriptor readback is not pixel coverage.
local function finite(x) return type(x)=='number' and x==x and math.abs(x)<math.huge end
local function between(n,a,b) return finite(n) and n>=a and n<=b end
local function geometry(c)
    if c.What=='Mask/Image' then
        return nonempty(c.MaskDigest,256) and nonempty(c.WholeImageArea,512) and nonempty(c.MaskID,256)
    elseif c.What=='Mask/Paint' then
        local count=0
        for _,dab in ipairs(type(c.Dabs)=='table' and c.Dabs or {}) do
            if type(dab)=='string' then
                local x,y=dab:match('^d%s+(%S+)%s+(%S+)%s*$')
                if x and finite(tonumber(x)) and finite(tonumber(y)) then count=count+1 end
            end
        end
        return count>0,count
    elseif c.What=='Mask/Aggregate' then
        if type(c.Masks)~='table' or #c.Masks==0 then return false end
        local count=0
        for _,child in ipairs(c.Masks) do
            local ok,n=geometry(child)
            if not ok then return false end
            count=count+(n or 0)
        end
        return true,count
    elseif c.What=='Mask/Gradient' then
        return finite(c.ZeroX) and finite(c.ZeroY) and finite(c.FullX) and finite(c.FullY)
            and (c.ZeroX~=c.FullX or c.ZeroY~=c.FullY)
    elseif c.What=='Mask/CircularGradient' then
        return finite(c.Left) and finite(c.Right) and finite(c.Top) and finite(c.Bottom)
            and c.Left<c.Right and c.Top<c.Bottom
    end
    return false
end

local function uid()
    return (import 'LrUUID').generateUUID():gsub('-',''):upper()
end

local function components(shapes,create)
    assert(type(shapes)=='table' and #shapes>=1 and #shapes<=16,'Invalid shapes')
    local out,remaining={},4096
    for i,s in ipairs(shapes) do
        local op=s.op or 'add'
        assert(op=='add' or op=='intersect' or op=='subtract','Invalid shape operation')
        assert(not create or i>1 or op=='add','First component must add')
        local c={MaskActive=true, MaskSyncID=uid(), MaskName=s.kind, MaskInverted=op=='intersect',
            MaskBlendMode=op=='add' and 0 or 1, MaskValue=op=='add' and 1 or 0}
        if s.kind=='brush' then
            assert(between(s.radius,.001,1) and between(s.flow,1,100) and between(s.feather,0,100),'Invalid brush')
            assert(type(s.path)=='table' and #s.path>=1 and #s.path<=128,'Invalid path')
            -- Lightroom omits the default full-flow marker on readback.
            local dabs={}
            if s.flow<100 then dabs[1]=string.format('f %.4f',s.flow/100) end
            for j,p in ipairs(s.path) do
                assert(type(p)=='table' and #p==2 and between(p[1],0,1) and between(p[2],0,1),'Invalid point')
                local a=s.path[j-1] or p
                local dx,dy=p[1]-a[1],p[2]-a[2]
                local steps=math.max(1,math.ceil(math.sqrt(dx*dx+dy*dy)/(.30*s.radius)))
                remaining=remaining-steps
                assert(remaining>=0,'Brush exceeds 4096 dabs. Split into smaller paths.')
                for k=1,steps do
                    dabs[#dabs+1]=string.format('d %.6f %.6f',a[1]+dx*k/steps,a[2]+dy*k/steps)
                end
            end
            c.What='Mask/Aggregate'
            c.Masks={{What='Mask/Paint',MaskActive=true,MaskSyncID=uid(),MaskName='Brush',
                MaskBlendMode=0,MaskInverted=false,MaskValue=1,Radius=s.radius,Flow=s.flow/100,
                CenterWeight=1-s.feather/100,Dabs=dabs}}
        else
            local b=s.bounds
            assert(type(b)=='table' and #b==4,'Invalid bounds')
            for j=1,4 do assert(between(b[j],-4,5),'Invalid coordinate') end
            if s.kind=='linear' then
                c.What='Mask/Gradient'
                c.ZeroX,c.ZeroY,c.FullX,c.FullY=b[1],b[2],b[3],b[4]
            else
                assert(s.kind=='radial' and between(s.angle or 0,-360,360) and between(s.feather,0,100)
                    and (s.inside==nil or type(s.inside)=='boolean'),'Invalid radial')
                c.What='Mask/CircularGradient'
                c.Left,c.Top,c.Right,c.Bottom=b[1],b[2],b[3],b[4]
                c.Angle,c.Feather,c.Midpoint,c.Roundness,c.Flipped,c.Version=s.angle or 0,s.feather,50,0,false,2
                if s.inside==false then c.MaskInverted=not c.MaskInverted end
                c.Flipped=not c.MaskInverted
            end
        end
        assert(geometry(c),'Degenerate geometry')
        out[i]=c
    end
    return out
end

local function summary(settings)
    local result = Json.array()
    for _, group in ipairs(groups(settings)) do
        local entry = {correction_id=group.CorrectionSyncID, name=group.CorrectionName,
            active=group.CorrectionActive ~= false, settings={}, components=Json.array(), segmentation_data_present=true}
        for key, value in pairs(group) do if fields[key] then entry.settings[key] = value end end
        local components = group.CorrectionMasks or {}
        if #components == 0 then entry.segmentation_data_present = false end
        for _, component in ipairs(components) do
            local generated,dabs = geometry(component)
            local active = component.MaskActive ~= false and (component.ErrorReason == nil or component.ErrorReason == 0)
            if not generated or not active then entry.segmentation_data_present = false end
            entry.components[#entry.components+1] = {mask_id=component.MaskID, mask_sync_id=component.MaskSyncID,
                what=component.What, name=component.MaskName, active=active, error_reason=component.ErrorReason,
                mask_digest=component.MaskDigest, mask_subtype=component.MaskSubType, geometry_present=generated,dab_count=dabs}
        end
        result[#result+1] = entry
    end
    return result
end

local function same(a, b) return canonical(a) == canonical(b) end
-- Lightroom assigns MaskID and defaults on first render. Compare every
-- submitted field and array cardinality without rejecting generated metadata.
local function retained(expected,actual,paintFlow)
    if type(expected)=='number' and type(actual)=='number' then
        -- LR can store 0.30 as 0.299998. Keep geometry and the Dabs stream strict.
        return math.abs(expected-actual) < (paintFlow and 3e-6 or 1e-6)
    end
    if type(expected)~='table' then return expected==actual end
    if type(actual)~='table' or #expected~=#actual then return false end
    for key,value in pairs(expected) do
        if not retained(value,actual[key],expected.What=='Mask/Paint' and key=='Flow') then return false end
    end
    return true
end
local function mismatch(before, after, id, params)
    local out = Json.array()
    for key, value in pairs(before) do
        if key ~= 'MaskGroupBasedCorrections' and key ~= 'HasSettings' and key ~= 'UUID' and not same(value, after[key]) then out[#out+1] = key end
    end
    for _, group in ipairs(groups(before)) do
        if group.CorrectionSyncID ~= id then
            local current = groupById(after, group.CorrectionSyncID)
            if not current or not same(group, current) then out[#out+1] = 'existing_mask:' .. tostring(group.CorrectionSyncID) end
        end
    end
    local group = groupById(after, id)
    for key, value in pairs(params.settings or {}) do
        if not group or type(group[key]) ~= 'number' or math.abs(group[key]-value) > 1e-6 then out[#out+1] = key end
    end
    if params.name and (not group or group.CorrectionName ~= params.name) then out[#out+1] = 'CorrectionName' end
    return out
end

function Masks.run(params, prepareSelection)
    local action = validate(params)
    local cat = LrApplication.activeCatalog()
    local photo = cat:findPhotoByUuid(params.photo_uuid)
    if not photo then error('Photo not found') end
    local before = photo:getDevelopSettings() or {}
    if action == 'inspect' then
        return {status='inspected', photo_uuid=params.photo_uuid, expected_token=token(photo, before, cat),
            copy_name=CopyPolicy.name(photo), edit_protected=CopyPolicy.protected(photo),
            is_virtual_copy=photo:getRawMetadata('isVirtualCopy'), masks=summary(before), coverage_verified=false}
    end
    if not photo:getRawMetadata('isVirtualCopy') then error('Native SDK mask writes require an isolated virtual copy') end
    CopyPolicy.requireEditable(photo)
    if token(photo, before, cat) ~= params.expected_token then error('Native mask conflict: inspect again') end
    if action == 'update' and not groupById(before, params.correction_id) then error('Mask not found') end
    local additions=params.shapes and components(params.shapes,action=='create')
    local LrDevelopController = import 'LrDevelopController'
    local context = UiContext.capture(cat)
    local result = {photo_uuid=params.photo_uuid, status='not_started', mask_exists=false,
        segmentation_data_present=false, catalog_applied=false, coverage_verified=false,
        preview_required=true, before_settings=before}
    local phase = 'prepare'
    local ok, failure = LrTasks.pcall(function()
        prepareSelection(photo, context)
        context.expected_module = 'develop'
        LrApplicationView.switchToModule('develop')
        for attempt = 1, 30 do
            if cat:getTargetPhoto() == photo and LrApplicationView.getCurrentModuleName() == 'develop' then break end
            LrTasks.sleep(0.1)
        end
        local function guard()
            Safety.authorize('native_mask', params, cat:getPath())
            CopyPolicy.requireEditable(photo)
            if not UiContext.catalogMatches(context) or not UiContext.owns(context) or cat:getTargetPhoto() ~= photo
                or LrApplicationView.getCurrentModuleName() ~= 'develop' then error('Develop target changed') end
        end
        guard()
        LrDevelopController.goToMasking()
        LrTasks.sleep(0.5)
        guard()
        if token(photo, photo:getDevelopSettings() or {}, cat) ~= params.expected_token then error('Native mask conflict after loading photo: inspect again') end
        local id = params.correction_id
        if additions and action=='create' then
            id=uid()
        elseif action == 'create' then
            local old = {}
            for _, group in ipairs(groups(before)) do old[group.CorrectionSyncID] = true end
            phase = 'create_requested'
            -- The SDK can return nil while asynchronous inference continues.
            -- Issue creation ONCE, then observe new Catalog IDs; never replay it.
            local sdkReturn = LrDevelopController.createNewMask('aiSelection', params.mask_type)
            result.sdk_return = sdkReturn ~= nil and tostring(sdkReturn) or nil
            local generationDeadline = os.time() + 31
            for attempt = 1, 300 do
                guard()
                local newlyCreated = {}
                for _, group in ipairs(groups(photo:getDevelopSettings() or {})) do
                    if group.CorrectionSyncID and not old[group.CorrectionSyncID] then newlyCreated[#newlyCreated+1] = group end
                end
                if #newlyCreated > 1 then error('Multiple new masks appeared; refusing to choose') end
                if #newlyCreated == 1 then
                    id = newlyCreated[1].CorrectionSyncID
                    local item = summary({MaskGroupBasedCorrections=newlyCreated})[1]
                    if item.segmentation_data_present then break end
                end
                if os.time() >= generationDeadline or attempt == 300 then break end
                LrTasks.sleep(0.1)
            end
            result.correction_id = id
            if not id then result.status='creation_pending_or_failed'; return end
        elseif action == 'recompute' then
            if type(photo.updateAISettings) ~= 'function' then error('SDK updateAISettings unavailable') end
            phase = 'recompute_requested'
            photo:updateAISettings()
        end
        result.correction_id = id
        local expectedComponents
        if id and (additions or next(params.settings or {}) or params.name) then
            guard()
            local settings = photo:getDevelopSettings() or {}
            local target = groupById(settings, id)
            local baseline=token(photo,settings,cat)
            if (additions or action=='update') and baseline~=params.expected_token then error('Mask conflict before adjustment') end
            if additions and action=='create' then
                assert(not target,'Duplicate correction ID')
                target={What='Correction',CorrectionSyncID=id,CorrectionName=params.name or 'ToneRelay',
                    CorrectionActive=true,CorrectionAmount=1,CorrectionMasks={}}
                settings.MaskGroupBasedCorrections=settings.MaskGroupBasedCorrections or {}
                table.insert(settings.MaskGroupBasedCorrections,target)
            end
            if not target then error('Created mask disappeared') end
            if additions then
                for _,c in ipairs(additions) do table.insert(target.CorrectionMasks,c) end
            end
            expectedComponents=target.CorrectionMasks
            for key, value in pairs(params.settings or {}) do target[key] = value end
            if params.name then target.CorrectionName = params.name end
            phase = 'adjustment_requested'
            local writeResult = cat:withWriteAccessDo('ToneRelay native mask adjustment', function()
                guard()
                if token(photo,photo:getDevelopSettings() or {},cat)~=baseline then error('Mask changed during write wait') end
                photo:applyDevelopSettings({MaskGroupBasedCorrections=settings.MaskGroupBasedCorrections}, 'ToneRelay mask adjustment')
            end, {timeout=15})
            if writeResult ~= nil and writeResult ~= 'executed' then error('Mask write gate did not execute') end
        end
        phase = 'readback'
        -- Separate asynchronous segmentation from numeric field readback.
        -- Never spin for the full inference budget on an already built mask.
        local started = os.time()
        local attempts = additions and 15 or 300
        for attempt = 1, attempts do
            guard()
            local after = photo:getDevelopSettings() or {}
            local entries = summary(after)
            local generated = #entries > 0
            local exists = false
            for _, item in ipairs(entries) do
                if (action == 'recompute' or item.correction_id == id) then
                    if item.correction_id == id then exists = true end
                    if not item.segmentation_data_present then generated = false end
                end
            end
            local mismatches = mismatch(before, after, id, params)
            if expectedComponents then
                local current=groupById(after,id)
                if not current or not retained(expectedComponents,current.CorrectionMasks) then
                    mismatches[#mismatches+1]='CorrectionMasks'
                end
            end
            if action == 'recompute' then
                mismatches = Json.array(); exists = #entries > 0
                for key, value in pairs(before) do
                    if key ~= 'MaskGroupBasedCorrections' and key ~= 'HasSettings' and key ~= 'UUID' and not same(value, after[key]) then mismatches[#mismatches+1] = key end
                end
                for _, old in ipairs(groups(before)) do
                    local current = groupById(after, old.CorrectionSyncID)
                    if not current then mismatches[#mismatches+1] = 'missing_mask:' .. tostring(old.CorrectionSyncID)
                    else
                        for key, value in pairs(old) do
                            if (fields[key] or key == 'CorrectionName' or key == 'CorrectionActive') and not same(value, current[key]) then mismatches[#mismatches+1] = key end
                        end
                    end
                end
            end
            result.masks=entries; result.mask_exists=exists; result.segmentation_data_present=generated and exists
            result.readback_mismatches=mismatches; result.after_settings=after
            if result.segmentation_data_present and #mismatches == 0 then
                result.catalog_applied=true; result.status=action == 'create' and 'created' or 'applied'; break
            end
            local budget = additions and 2 or (result.segmentation_data_present and 4 or 31)
            if attempt == attempts or os.time() - started >= budget then break end
            LrTasks.sleep(0.1)
        end
        if not result.catalog_applied then result.status='readback_pending_or_mismatch' end
        result.expected_token=token(photo, photo:getDevelopSettings() or {}, cat)
    end)
    if not ok then result.status='failed'; result.error=tostring(failure); result.failure_phase=phase end
    local restored, report = LrTasks.pcall(function() return UiContext.restore(context) end)
    result.ui_context=restored and report or UiContext.unavailable('restore_failed')
    return result
end

return Masks
