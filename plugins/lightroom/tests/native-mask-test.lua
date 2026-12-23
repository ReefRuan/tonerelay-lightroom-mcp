local plugin = assert(arg[1], 'plugin directory required')
package.path = plugin .. '/?.lua;' .. package.path
local function clone(v)
    if type(v) ~= 'table' then return v end
    local out = {}; for k, item in pairs(v) do out[k] = clone(item) end; return out
end
local initial = {Exposure2012=.32, Temperature=4050, Tint=6, WhiteBalance='As Shot',
    MaskGroupBasedCorrections={{CorrectionSyncID='existing', CorrectionName='Keep me', CorrectionActive=true,
        LocalExposure2012=0, CorrectionMasks={{What='Mask/Image', MaskID='old', MaskDigest='old-digest', WholeImageArea='0,0,1,1'}}}}}
local photo = {settings=clone(initial), virtual=true}
photo.copyName = 'TRLR'
function photo:getDevelopSettings() return clone(self.settings) end
function photo:getFormattedMetadata(key) if key == 'copyName' then return self.copyName end end
function photo:getRawMetadata(key) if key == 'uuid' then return 'copy' elseif key == 'isVirtualCopy' then return self.virtual end end
function photo:applyDevelopSettings(settings)
    for k, value in pairs(settings) do self.settings[k] = clone(value) end
end
local selected, module, calls, pending, ticks, interfere, failCreate, generate = photo, 'library', 0, false, 0, false, false, true
local renameOnSleep = false
local cat = {}
function cat:getPath() return '/catalog.lrcat' end
function cat:findPhotoByUuid(id) if id == 'copy' then return photo end end
function cat:getTargetPhoto() return selected end
function cat:withWriteAccessDo(_, fn) fn(); return 'executed' end
local controller = {goToMasking=function() end}
function controller.createNewMask(kind, subtype)
    assert(kind == 'aiSelection' and subtype == 'subject')
    calls = calls+1
    if failCreate then error('SDK unavailable') end
    pending=true; ticks=0
    return nil
end
function photo:updateAISettings()
    for _, group in ipairs(self.settings.MaskGroupBasedCorrections) do
        for _, component in ipairs(group.CorrectionMasks) do
            component.MaskDigest='generated'; component.WholeImageArea='0,0,1,1'; component.MaskID=component.MaskID or 'native'
        end
    end
end
local copyPolicyPrefs = {}
local serial=0
import = function(name)
    if name=='LrUUID' then return {generateUUID=function() serial=serial+1;return string.format('%032x',serial) end} end
    if name == 'LrPrefs' then return {prefsForPlugin=function() return copyPolicyPrefs end} end
    if name == 'LrApplication' then return {activeCatalog=function() return cat end} end
    if name == 'LrApplicationView' then return {getCurrentModuleName=function() return module end, switchToModule=function(m) module=m end} end
    if name == 'LrDevelopController' then return controller end
    if name == 'LrMD5' then return {digest=function(s) local n=0;for i=1,#s do n=(n*31+s:byte(i))%2147483647 end;return string.format('%032x',n) end} end
    if name == 'LrTasks' then return {pcall=pcall,sleep=function()
        if interfere then selected={} end
        if renameOnSleep then photo.copyName='renamed during write';renameOnSleep=false end
        if pending and generate then
            ticks=ticks+1
            if ticks == 2 then
                photo.settings.MaskGroupBasedCorrections[#photo.settings.MaskGroupBasedCorrections+1]={
                    CorrectionSyncID='new-id', CorrectionName='Mask 2', CorrectionActive=true, LocalExposure2012=0,
                    CorrectionMasks={{What='Mask/Image',MaskID='generated',MaskDigest='new-digest',WholeImageArea='0,0,1,1'}}}
                pending=false
            end
        end
    end} end
    return {}
end
package.loaded.UiContext={capture=function() return {target=selected,module=module} end,
    catalogMatches=function() return true end, owns=function() return selected == photo end,
    restore=function(c) selected=c.target;module=c.module;return {status='restored'} end,
    unavailable=function() return {status='unavailable'} end}
local Safety = require 'Safety'
local Masks = require 'NativeMasks'
local function args(action)
    return {photo_uuid='copy', action=action, mask_type='subject', expected_access_mode='full',
        expected_catalog_identity=Safety.catalogIdentity(cat:getPath()), request_id='test',
        expected_token=Masks.run({photo_uuid='copy'}, function() end).expected_token}
end
for _, key in ipairs({'LocalShadows2012', 'LocalHighlights2012'}) do
    local invalid = args('create')
    invalid.settings = {[key]=18}
    local ok, err = pcall(Masks.run, invalid, function() end)
    assert(not ok and tostring(err):find('native units', 1, true) and calls == 0)
end
local shapes=args('create')
shapes.mask_type=nil
shapes.shapes={{kind='brush',path={{.1,.4},{.6,.5}},radius=.05,feather=75,flow=30},
    {kind='linear',bounds={-.1,0,1,1},op='subtract'},
    {kind='radial',bounds={.2,.2,1.1,1},feather=60,op='intersect'}}
shapes.settings={LocalExposure2012=.15}
-- Real SDK readback quantizes Flow even when every stored dab is identical.
local apply = photo.applyDevelopSettings
local function checkBrush(change, expected, flow)
    photo.settings=clone(initial)
    function photo:applyDevelopSettings(settings)
        apply(self, settings)
        change(self.settings.MaskGroupBasedCorrections[2].CorrectionMasks[1].Masks[1])
    end
    local test=clone(shapes)
    test.shapes[1].flow=flow or 30
    test.expected_token=args('create').expected_token
    local receipt=Masks.run(test,function() selected=photo end)
    assert(receipt.status==expected, receipt.status .. ' vs ' .. expected)
    if expected~='created' then assert(receipt.readback_mismatches[1]=='CorrectionMasks') end
end
checkBrush(function(b) b.Flow=.299998 end, 'created')
checkBrush(function(b) b.Flow=.300002 end, 'created')
checkBrush(function(b) b.Flow=.30001 end, 'readback_pending_or_mismatch')
checkBrush(function(b) b.Radius=.050002 end, 'readback_pending_or_mismatch')
checkBrush(function(b) table.remove(b.Dabs) end, 'readback_pending_or_mismatch')
checkBrush(function(b) b.Dabs[2]='d 0.100001 0.400000' end, 'readback_pending_or_mismatch')
local function omitDefaultFlow(b)
    if b.Dabs[1]=='f 1.0000' then table.remove(b.Dabs,1) end
end
checkBrush(omitDefaultFlow, 'created', 100)
checkBrush(function(b) table.remove(b.Dabs,1) end, 'readback_pending_or_mismatch', 99)
checkBrush(function(b) omitDefaultFlow(b);table.remove(b.Dabs,1) end, 'readback_pending_or_mismatch', 100)
photo.applyDevelopSettings=apply
photo.settings=clone(initial)
local geo=Masks.run(shapes,function() selected=photo end)
assert(geo.status=='created' and geo.masks[2].components[1].dab_count>2 and not geo.coverage_verified)
local target=photo.settings.MaskGroupBasedCorrections[2]
assert(target.CorrectionMasks[2].MaskValue==0 and target.CorrectionMasks[3].MaskBlendMode==1)
local more=args('update')
more.mask_type=nil;more.correction_id=geo.correction_id;more.shapes={{kind='linear',bounds={0,0,.5,.5}}}
assert(Masks.run(more,function() selected=photo end).catalog_applied)
assert(#photo.settings.MaskGroupBasedCorrections[2].CorrectionMasks==4)
photo.settings.MaskGroupBasedCorrections[2].CorrectionMasks[1].Masks[1].Dabs={}
assert(not Masks.run({photo_uuid='copy'},function() end).masks[2].components[1].geometry_present)
photo.settings=clone(initial)
local inspected = Masks.run({photo_uuid='copy'}, function() end)
assert(inspected.status == 'inspected' and inspected.copy_name == 'TRLR' and not inspected.edit_protected)
local p=args('create');p.name='SDK Subject';p.settings={LocalExposure2012=.1}
local result=Masks.run(p,function() selected=photo end)
assert(result.status == 'created' and result.catalog_applied and result.segmentation_data_present)
assert(calls == 1 and result.correction_id == 'new-id', 'nil SDK return must poll, not repeat creation')
assert(photo.settings.Exposure2012 == .32 and photo.settings.Temperature == 4050)
assert(photo.settings.MaskGroupBasedCorrections[1].CorrectionName == 'Keep me')
assert(photo.settings.MaskGroupBasedCorrections[2].LocalExposure2012 == .1)
assert(module == 'library' and result.ui_context.status == 'restored')
local u=args('update');u.mask_type=nil;u.correction_id='new-id';u.settings={LocalTint=.2}
assert(Masks.run(u,function() selected=photo end).status == 'applied')
photo.virtual=false
assert(not pcall(Masks.run,args('create'),function() end), 'master writes must fail')
photo.virtual=true
local bad=args('create');bad.expected_token='stale'
assert(not pcall(Masks.run,bad,function() end), 'stale token must fail')
assert(calls == 1)
photo.settings=clone(initial);generate=false;pending=false
local realTime, fakeSeconds = os.time, 0
os.time=function() fakeSeconds=fakeSeconds+5; return fakeSeconds end
result=Masks.run(args('create'),function() selected=photo end)
os.time=realTime
assert(fakeSeconds >= 35 and fakeSeconds <= 45, 'delayed SDK yields must stop observation on wall time')
assert(result.status == 'creation_pending_or_failed' and calls == 2 and not result.catalog_applied)
generate=true;pending=false;interfere=true
result=Masks.run(args('create'),function() selected=photo end)
assert(result.status == 'failed' and result.failure_phase == 'prepare' and calls == 2)
interfere=false;selected=photo;pending=false;failCreate=true
result=Masks.run(args('create'),function() selected=photo end)
assert(result.status == 'failed' and result.failure_phase == 'create_requested' and calls == 3)
failCreate=false
photo.settings.MaskGroupBasedCorrections[1].CorrectionMasks[1].MaskDigest=nil
assert(Masks.run(args('recompute'),function() selected=photo end).status == 'applied')
photo.copyName='归档-勿改'
require('CopyPolicy').setProtected(photo, true)
inspected=Masks.run({photo_uuid='copy'},function() end)
assert(inspected.status == 'inspected' and inspected.edit_protected)
assert(not pcall(Masks.run,args('create'),function() selected=photo end), 'protected copy writes must fail')
require('CopyPolicy').setProtected(photo, false)
photo.copyName='TRLR'
renameOnSleep=true
result=Masks.run(args('create'),function() selected=photo end)
assert(result.status ~= 'failed' and calls == 4, 'ordinary rename must not block an exact UUID mask operation')
print('native-mask-test: passed')
