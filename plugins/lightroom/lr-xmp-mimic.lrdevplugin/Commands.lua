-- Phase 2 bridge commands. Every command takes the job params table and
-- returns a result table (or raises via error()). Bridge.lua authorizes every
-- job through Safety before dispatch. Develop writes use virtual copies;
-- explicit photo-mark commands organize the named photo's metadata only.
local LrApplication = import 'LrApplication'
local LrApplicationView = import 'LrApplicationView'
local LrExportSession = import 'LrExportSession'
local LrFileUtils = import 'LrFileUtils'
local LrPathUtils = import 'LrPathUtils'
local LrTasks = import 'LrTasks'

local Safety = require 'Safety'
local Catalog = require 'Catalog'
local CatalogFolders = require 'CatalogFolders'
local Json = require 'Json'
local Presets = require 'Presets'
local PhotoMarks = require 'PhotoMarks'
local State = require 'State'
local Util = require 'Util'
local UiContext = require 'UiContext'
local ExportResult = require 'ExportResult'
local Sidecar = require 'Sidecar'
local NativeMasks = require 'NativeMasks'
local CopyPolicy = require 'CopyPolicy'
local PluginVersion = (require 'Info').VERSION
local PLUGIN_VERSION = string.format('%d.%d.%d.%d', PluginVersion.major, PluginVersion.minor, PluginVersion.revision, PluginVersion.build)
local PLUGIN_BUILD_ID = 'tonerelay-0.9.0.0-r1'

local Commands = {}

Commands.get_photo_marks = PhotoMarks.get
Commands.list_catalog_folders = CatalogFolders.list
Commands.list_folder_photos = CatalogFolders.photos
Commands.set_photo_marks = PhotoMarks.set
Commands.restore_photo_marks = PhotoMarks.restore
Commands.update_xmp_sidecar = Sidecar.prepare
Commands.apply_mask = Sidecar.prepare

-- Develop settings exposed to the runtime. Anything outside this whitelist
-- is never written by the bridge.
-- Lightroom Classic 15.4.1 本地校验：
-- 分离色调 5 键、三轮调色 9 键、裁剪后暗角 6 键，写入后均被原样回读。
-- ColorGradeShadowHue/Sat、ColorGradeHighlightHue/Sat 四个键 LR 15.4.1 不认
-- （回读为 nil），故不收录——它们仍走透传，由 readback_mismatches 如实报告。
Commands.WRITABLE_SETTINGS = {
    'Exposure2012', 'Contrast2012', 'Highlights2012', 'Shadows2012',
    'Whites2012', 'Blacks2012', 'Temperature', 'Tint',
    'Vibrance', 'Saturation', 'IncrementalTemperature', 'IncrementalTint',
    'ToneCurvePV2012', 'ToneCurvePV2012Red', 'ToneCurvePV2012Green', 'ToneCurvePV2012Blue',
    -- 分离色调
    'SplitToningShadowHue', 'SplitToningShadowSaturation',
    'SplitToningHighlightHue', 'SplitToningHighlightSaturation', 'SplitToningBalance',
    -- 三轮调色
    'ColorGradeMidtoneHue', 'ColorGradeMidtoneSat', 'ColorGradeMidtoneLum',
    'ColorGradeShadowLum', 'ColorGradeHighlightLum',
    'ColorGradeGlobalHue', 'ColorGradeGlobalSat', 'ColorGradeGlobalLum',
    'ColorGradeBlending',
    -- 裁剪后暗角
    'PostCropVignetteAmount', 'PostCropVignetteMidpoint', 'PostCropVignetteFeather',
    'PostCropVignetteRoundness', 'PostCropVignetteStyle', 'PostCropVignetteHighlightContrast',
}

for _, family in ipairs({ 'Hue', 'Saturation', 'Luminance' }) do
    for _, color in ipairs({ 'Red', 'Orange', 'Yellow', 'Green', 'Aqua', 'Blue', 'Purple', 'Magenta' }) do
        Commands.WRITABLE_SETTINGS[#Commands.WRITABLE_SETTINGS + 1] = family .. 'Adjustment' .. color
    end
end

local function catalog()
    return LrApplication.activeCatalog()
end

local function findPhoto(uuid)
    if type(uuid) ~= 'string' or uuid == '' then
        error('Missing or invalid photo_uuid.')
    end
    local photo = catalog():findPhotoByUuid(uuid)
    if not photo then
        error('No photo with uuid ' .. uuid .. ' in the active catalog.')
    end
    return photo
end

-- Shared write-gate wrapper for the solo command path. The cores below are
-- gate-free on purpose: LR's SDK forbids nested catalog write gates, so the
-- batch runner (run_batch, end of file) can open ONE gate around a run of
-- cores. A solo command therefore behaves exactly as before -- one gate
-- around the write -- and a batch gets the same guarantee for the whole run.
local function withWriteGate(label, timeout, fn)
    local result
    local writeResult = catalog():withWriteAccessDo(label, function()
        result = fn()
    end, { timeout = timeout })
    if writeResult ~= nil and writeResult ~= 'executed' then
        error('Catalog write did not execute (result: ' .. tostring(writeResult) .. ').')
    end
    return result
end

-- 不是显影参数：LR 自己维护的元数据，写它只会制造不一致。
Commands.DENY_SETTINGS = {
    PresetType = true, Cluster = true, UUID = true, HasSettings = true,
    CameraProfileDigest = true, History = true, Snapshots = true,
    ToneCurveName = true, ToneCurveName2012 = true,
}

-- 已知字段的范围。**不在这张表里的字段不做范围校验** —— 范围是 Lightroom 的事，
-- 底座只保证类型对、写进去、读回来。拒绝一个没人写下边界的字段，等于把
-- 「引擎不认识它」变成「用户不能改它」。
local knownBounds = {
    Exposure2012 = { -5, 5 }, Temperature = { 2000, 50000 }, Tint = { -150, 150 },
}

local function isNumber(v)
    return type(v) == 'number' and v == v and v < math.huge and v > -math.huge
end

local function isNumericArray(v)
    if type(v) ~= 'table' then return false end
    local n = #v
    if n < 2 or n > 512 then return false end
    for i = 1, n do
        if not isNumber(v[i]) then return false end
    end
    return true
end

-- 透传的准入：数字、布尔（开关）、数值数组（曲线/混色）、以及嵌套表（蒙版/修饰）。
-- 嵌套表交给 Lightroom，由写入后的回读来判断它到底认不认。
local function acceptableValue(key, value)
    if Commands.DENY_SETTINGS[key] then
        return false, '不是显影参数，底座不写它'
    end
    if isNumber(value) or type(value) == 'boolean' or isNumericArray(value) then
        return true
    end
    if type(value) == 'table' then
        return true
    end
    return false, '值类型不受支持：只接受数字、布尔、数值数组或嵌套表'
end

local curveKeys = { ToneCurvePV2012 = true, ToneCurvePV2012Red = true,
    ToneCurvePV2012Green = true, ToneCurvePV2012Blue = true }
local wbKeys = { Temperature = true, Tint = true, IncrementalTemperature = true, IncrementalTint = true }

-- 注意：这条**不是**回读路径。真正的回读是 get_develop_snapshot，它直接返回
-- photo:getDevelopSettings() 原始全量（实测 171 个键），从来就没有被白名单限制过 ——
-- 所以「用户在 Lightroom 界面里手动改的字段看不见」这个担心不成立。
-- normalizedSettings 服务的是另外两条路：插件内存 baseline（capture_baseline）与
-- reset_to_baseline 写回。留成白名单范围内的标量，是为了 reset 时不要拿一个
-- 171 键的表去构造 preset —— 那条路没有回读兜底，改坏了不容易发现。
local function normalizedSettings(photo)
    local raw = photo:getDevelopSettings() or {}
    local out = {}
    for _, key in ipairs(Commands.WRITABLE_SETTINGS) do
        local value = raw[key]
        if type(value) == 'number' or (curveKeys[key] and type(value) == 'table') then
            out[key] = value
        end
    end
    return out
end

local function photoInfo(photo)
    if not photo then
        return nil
    end
    local dimensions = photo:getRawMetadata('dimensions') or {}
    local isCopy = photo:getRawMetadata('isVirtualCopy') == true
    local master = photo
    if isCopy then master = photo:getRawMetadata('masterPhoto') end
    return {
        uuid = photo:getRawMetadata('uuid'),
        file_name = photo:getFormattedMetadata('fileName') or '',
        copy_name = photo:getFormattedMetadata('copyName') or '',
        is_virtual_copy = isCopy,
        master_uuid = master and master:getRawMetadata('uuid') or nil,
        edit_protected = isCopy and CopyPolicy.protected(photo) or false,
        width = dimensions.width or 0,
        height = dimensions.height or 0,
    }
end

function Commands.probe_client(_)
    local activeCatalog = LrApplication.activeCatalog()
    local catalogPath = activeCatalog and activeCatalog:getPath()
    if type(catalogPath) ~= 'string' or catalogPath == '' then
        return {
            lr_version = LrApplication.versionString(),
            plugin_version = PLUGIN_VERSION,
            build_id = PLUGIN_BUILD_ID,
            catalog_open = false,
            access_mode = Safety.getAccessMode(),
            catalog_authorized = false,
            capabilities = {
                expected_catalog_identity = true,
                expected_access_mode = true,
                catalog_identity = true,
            },
        }
    end
    local policy = Safety.catalogPolicy(catalogPath)
    return {
        lr_version = LrApplication.versionString(),
        plugin_version = PLUGIN_VERSION,
        build_id = PLUGIN_BUILD_ID,
        catalog_open = true,
        capabilities = { expected_catalog_identity = true, expected_access_mode = true,
            catalog_identity = true, develop_snapshot = true,
            in_place_settings_v1 = true, field_guard_v1 = true, explicit_copy_protection_v1 = true,
            copy_protection_v1 = true,
            develop_presets_read = true, hsl = true, white_balance = true, curves = true,
            catalog_search = true, catalog_folders_v1 = true, current_folder_selection = true, photo_marks_v1 = true,
            sidecar_context_v1 = true,
            preview_fast_request_jpeg_thumbnail = true,
            preview_fast_thumbnail_unavailable_code = true,
            ui_context_restore_v1 = true,
            passthrough_settings = true, split_toning = true, color_grade = true,
            post_crop_vignette = true, local_masks = true },
        access_mode = policy.access_mode,
        catalog_identity = policy.catalog_identity,
        catalog_id = Safety.catalogId(catalogPath),
        sandbox = policy.sandbox,
        sandbox_registered = policy.sandbox_registered,
        sandbox_matches_active = policy.sandbox_matches_active,
        catalog_authorized = policy.catalog_authorized,
    }
end

function Commands.list_develop_presets(params)
    return Presets.list(params)
end

function Commands.get_develop_preset(params)
    return Presets.get(params)
end

function Commands.compare_develop_presets(params)
    return Presets.compare(params)
end

function Commands.get_selection(_)
    local target = catalog():getTargetPhoto()
    return {
        target = photoInfo(target),
    }
end

-- Current target + the photos in exactly its own filesystem folder. The
-- folder path stays inside this module: callers receive only an opaque,
-- catalog-scoped identifier and the display-safe leaf name.
local DEFAULT_CURRENT_FOLDER_LIMIT = 10
local MAX_CURRENT_FOLDER_LIMIT = 100
local CURRENT_FOLDER_FIELDS = { limit = true, offset = true }

local function isFiniteInteger(value)
    return type(value) == 'number'
        and value == value
        and value > -math.huge
        and value < math.huge
        and value == math.floor(value)
end

local function currentFolderQuery(params)
    if params == nil then
        params = {}
    end
    if type(params) ~= 'table' then
        error('get_current_folder arguments must be an object.')
    end
    for key in pairs(params) do
        if CURRENT_FOLDER_FIELDS[key] ~= true and not Safety.isEnvelopeField(key) then
            error('get_current_folder contains unknown field: ' .. tostring(key))
        end
    end
    Safety.validateEnvelope(params)

    local limit = params.limit
    if limit == nil then
        limit = DEFAULT_CURRENT_FOLDER_LIMIT
    end
    if not isFiniteInteger(limit) or limit < 1 or limit > MAX_CURRENT_FOLDER_LIMIT then
        error('get_current_folder limit must be an integer from 1 to '
            .. MAX_CURRENT_FOLDER_LIMIT .. '.')
    end

    local offset = params.offset
    if offset == nil then
        offset = 0
    end
    if not isFiniteInteger(offset) or offset < 0 then
        error('get_current_folder offset must be a non-negative integer.')
    end
    return { limit = limit, offset = offset }
end

local function foldAscii(value)
    return (string.gsub(value, '[A-Z]', function(character)
        return string.char(string.byte(character) + 32)
    end))
end

local function sortFolderPhotos(photos)
    for _, photo in ipairs(photos) do
        photo._folded_file_name = foldAscii(photo.file_name)
    end
    table.sort(photos, function(left, right)
        if left._folded_file_name ~= right._folded_file_name then
            return left._folded_file_name < right._folded_file_name
        end
        return left.uuid < right.uuid
    end)
    for _, photo in ipairs(photos) do
        photo._folded_file_name = nil
    end
end

local function selectedFolder(activeCatalog, target)
    local okPath, photoPath = LrTasks.pcall(function()
        return target:getRawMetadata('path')
    end)
    if not okPath or type(photoPath) ~= 'string' or photoPath == '' then
        error('Selected photo folder is unavailable.')
    end
    local okParent, folderPath = LrTasks.pcall(function()
        return LrPathUtils.parent(photoPath)
    end)
    if not okParent or type(folderPath) ~= 'string' or folderPath == '' then
        error('Selected photo folder is unavailable.')
    end
    local okFolder, folder = LrTasks.pcall(function()
        return activeCatalog:getFolderByPath(folderPath)
    end)
    if not okFolder or folder == nil then
        error('Selected photo folder is unavailable in the active Catalog.')
    end
    return folder, folderPath
end

local function folderLabel(folder, folderPath)
    local ok, label = LrTasks.pcall(function()
        return folder:getName()
    end)
    if not ok or type(label) ~= 'string' or label == '' then
        local trimmed = string.gsub(folderPath, '[\\/]+$', '')
        label = string.match(trimmed, '([^\\/]+)$') or ''
    end
    if label == '' then
        error('Selected photo folder has no display name.')
    end
    return label
end

local function folderPhotos(folder)
    local ok, photos = LrTasks.pcall(function()
        return folder:getPhotos(false)
    end)
    if not ok or type(photos) ~= 'table' then
        error('Selected photo folder photos are unavailable.')
    end
    return photos
end

local function snapshotFolder(activeCatalog, target, siblings)
    local targetInfo
    local records = {}
    local ok = LrTasks.pcall(function()
        activeCatalog:withReadAccessDo(function()
            targetInfo = photoInfo(target)
            for _, photo in ipairs(siblings) do
                if photo:getRawMetadata('isVideo') ~= true then
                    records[#records + 1] = photoInfo(photo)
                end
            end
        end)
    end)
    if not ok then
        -- Do not propagate an SDK error: it can embed a local file path.
        error('Selected photo folder metadata is unavailable.')
    end
    return targetInfo, records
end

function Commands.get_current_folder(params)
    local query = currentFolderQuery(params)
    local activeCatalog = catalog()
    local target = activeCatalog:getTargetPhoto()
    if not target then
        return {
            total = 0,
            count = 0,
            limit = query.limit,
            offset = query.offset,
            has_more = false,
            photos = Json.array(),
        }
    end

    local folder, folderPath = selectedFolder(activeCatalog, target)
    local folderId = Safety.folderIdentity(activeCatalog:getPath(), folderPath)
    if folderId == '' then
        error('Selected photo folder could not be identified.')
    end
    local targetInfo, records = snapshotFolder(activeCatalog, target, folderPhotos(folder))
    sortFolderPhotos(records)

    local page = Json.array()
    local last = math.min(query.offset + query.limit, #records)
    for index = query.offset + 1, last do
        page[#page + 1] = records[index]
    end
    return {
        target = targetInfo,
        folder = { id = folderId, label = folderLabel(folder, folderPath) },
        total = #records,
        count = #page,
        limit = query.limit,
        offset = query.offset,
        has_more = query.offset + #page < #records,
        photos = page,
    }
end

function Commands.list_photos(params)
    local limit = tonumber(params.limit) or 500
    local photos = catalog():getAllPhotos()
    local out = {}
    for _, photo in ipairs(photos) do
        if photo:getRawMetadata('isVideo') ~= true then
            out[#out + 1] = photoInfo(photo)
            if #out >= limit then
                break
            end
        end
    end
    return { count = #out, photos = out }
end

-- Read-only library query. Catalog authorization happens once in Bridge.lua.
function Commands.search_photos(params)
    return Catalog.search(params)
end

local function importPhotoCore(params)
    local path = params.path
    if type(path) ~= 'string' or path == '' then
        error('import_photo requires a file path.')
    end
    if not LrFileUtils.exists(path) then
        error('File does not exist: ' .. path)
    end
    local photo = catalog():addPhoto(path)
    if not photo then
        error('Import returned no photo.')
    end
    return { photo = photoInfo(photo) }
end

function Commands.import_photo(params)
    return withWriteGate('ToneRelay: import photo', 30, function()
        return importPhotoCore(params)
    end)
end

-- Gate-free: the gate spans the whole loop now (solo path wraps once below,
-- batch wraps a run). A file whose addPhoto raises still aborts the job, as
-- before; a nil return is recorded per file instead of via gate result.
local function importPhotosCore(params)
    local paths = params.paths
    if type(paths) ~= 'table' or #paths == 0 then
        error('import_photos requires a non-empty paths array.')
    end
    if #paths > 1000 then
        error('Refusing to import more than 1000 files in one job.')
    end
    local imported = {}
    local failed = {}
    for _, path in ipairs(paths) do
        if LrFileUtils.exists(path) then
            local photo = catalog():addPhoto(path)
            if photo then
                imported[#imported + 1] = photoInfo(photo)
            else
                failed[#failed + 1] = { path = path, error = 'import returned no photo' }
            end
        else
            failed[#failed + 1] = { path = path, error = 'file does not exist' }
        end
    end
    return { imported = #imported, failed = failed }
end

function Commands.import_photos(params)
    return withWriteGate('ToneRelay: import photos', 30, function()
        return importPhotosCore(params)
    end)
end

function Commands.capture_baseline(params)
    local photo = findPhoto(params.photo_uuid)
    State.baselines[params.photo_uuid] = normalizedSettings(photo)
    return {
        photo = photoInfo(photo),
        baseline = State.baselines[params.photo_uuid],
    }
end

function Commands.get_develop_state(params)
    local photo = findPhoto(params.photo_uuid)
    return {
        photo = photoInfo(photo),
        settings = normalizedSettings(photo),
    }
end

-- Full read-only snapshot for detecting inherited state changes. Never accepted
-- as an arbitrary write payload; mutations remain on the develop whitelist.
function Commands.get_develop_snapshot(params)
    local photo = findPhoto(params.photo_uuid)
    local result = { photo = photoInfo(photo), settings = photo:getDevelopSettings() or {} }
    -- Explicit local handoff only. A virtual copy supplies its own settings but
    -- the master supplies the file. Ordinary snapshots never include paths.
    if params.raw_handoff == true then
        local master = photo
        if result.photo.is_virtual_copy then master = photo:getRawMetadata('masterPhoto') end
        if not master then error('RAW master unavailable') end
        result.raw_path = master:getRawMetadata('path')
    end
    return result
end

-- createVirtualCopies uses the selection. Keep the current source/module
-- whenever the source photo belongs there; only cross-source requests need
-- a temporary source change. Never clear filters or force the Library module.
local function prepareVirtualCopySelection(photo, context)
    local function guard()
        if context and not UiContext.catalogMatches(context) then
            error('Catalog changed while preparing virtual-copy selection.')
        end
        if context and not UiContext.owns(context) then
            error('UI context changed while preparing virtual-copy selection.')
        end
    end
    guard()
    local activeCatalog = catalog()
    local target = activeCatalog:getTargetPhoto()
    local selected = target and activeCatalog:getTargetPhotos() or {}
    if target == photo and #selected == 1 and selected[1] == photo then return end
    local function contains(photos)
        for _, item in ipairs(photos or {}) do if item == photo then return true end end
        return false
    end
    local present = contains(selected)
    -- Multiple selection makes this API return only the selection. In that
    -- case inspect active-source membership without deselecting the user.
    if not present and #selected <= 1 and activeCatalog.getMultipleSelectedOrAllPhotos then
        local ok, photos = LrTasks.pcall(function() return activeCatalog:getMultipleSelectedOrAllPhotos() end)
        present = ok and type(photos) == 'table' and contains(photos)
    end
    local sources, known = {}, false
    if not present and activeCatalog.getActiveSources then
        local ok, current = LrTasks.pcall(function() return activeCatalog:getActiveSources() end)
        if ok and type(current) == 'table' and #current > 0 then
            sources, known = current, true
            for _, item in ipairs(sources) do
                if item == activeCatalog.kAllPhotos then
                    present = true
                elseif (type(item) == 'table' or type(item) == 'userdata') and item.getPhotos then
                    local readOk, photos = LrTasks.pcall(function() return item:getPhotos(true) end)
                    if not readOk or type(photos) ~= 'table' then known = false
                    elseif contains(photos) then present = true end
                else known = false end
            end
        end
    end
    guard()
    if not present then
        if not known or (context and not context.sources) then
            error('source_membership_unavailable: cannot safely switch and restore the active source.')
        end
        local destination = activeCatalog.kAllPhotos
        if not destination then destination = { selectedFolder(activeCatalog, photo) } end
        guard()
        if context then context.expected_sources = type(destination) == 'table' and destination or { destination } end
        if activeCatalog:setActiveSources(destination) == false then
            error('Unable to activate a source containing the requested photo.')
        end
        if context then UiContext.noteSelection(context) end
        LrTasks.sleep(0.05)
        guard()
    end
    if context then context.allowed_targets[#context.allowed_targets + 1] = photo end
    -- Selection can be ignored while a source is settling. Retry only this
    -- UI setter, guarded after every yield, never virtual-copy creation.
    for attempt = 1, 10 do
        guard()
        activeCatalog:setSelectedPhotos(photo, {})
        if context then UiContext.noteSelection(context) end
        guard()
        local verified = activeCatalog:getTargetPhotos()
        if activeCatalog:getTargetPhoto() == photo and #verified == 1 and verified[1] == photo then return end
        if attempt < 10 then LrTasks.sleep(0.05) end
    end
    error('Lightroom did not select the requested source photo; filters were not changed.')
end

function Commands.select_photo(params)
    local photo = findPhoto(params.photo_uuid)
    if params.preserve_ui_context ~= nil and type(params.preserve_ui_context) ~= 'boolean' then
        error('preserve_ui_context must be a boolean.')
    end
    if params.preserve_ui_context then
        -- Reuse the exact preparation/restoration path without a Catalog write.
        -- This also allows acceptance after the one authorized copy is created.
        local context = UiContext.capture(catalog())
        local ok, info = LrTasks.pcall(function()
            prepareVirtualCopySelection(photo, context)
            return photoInfo(photo)
        end)
        local restored, report = LrTasks.pcall(function() return UiContext.restore(context) end)
        if not restored then report = UiContext.unavailable('restore_failed') end
        if not ok then error('select_photo: ' .. tostring(info) .. '; ui_context=' .. Json.encode(report)) end
        return { photo = info, ui_context = report }
    end
    prepareVirtualCopySelection(photo)
    return { photo = photoInfo(photo) }
end

function Commands.create_virtual_copy(params)
    local source = findPhoto(params.photo_uuid)
    local name = params.name or 'ToneRelay candidate'
    local context = UiContext.capture(catalog())
    local copy
    local sourceInfo, copyInfo
    -- The SDK documents createVirtualCopies as an asynchronous-task API, not
    -- a catalog write-gate API.  Calling it inside withWriteAccessDo makes LR
    -- 15.4.1 fail internally ("attempt to index a boolean value").
    local copies
    local phase = 'select_source'
    local ok, failure = LrTasks.pcall(function()
        prepareVirtualCopySelection(source, context)
        -- A cold Develop session can report the target before the controller
        -- accepts createVirtualCopies. Yield once after changing its target.
        if context.module=='develop' and context.target~=source then
            LrTasks.sleep(0.35)
            if not UiContext.catalogMatches(context) or not UiContext.owns(context)
                or context.catalog:getTargetPhoto()~=source or #context.catalog:getTargetPhotos()~=1 then
                error('Selection changed while preparing the virtual copy')
            end
        end
        if not UiContext.catalogMatches(context) then error('Catalog changed before virtual-copy creation.') end
        phase = 'create_copies'
        copies = context.catalog:createVirtualCopies(name)
        phase = 'read_copy_info'
        if type(copies) ~= 'table' or #copies ~= 1 then
            error('Expected exactly one virtual copy, got ' .. tostring(copies) .. '.')
        end
        copy = copies[1]
        context.allowed_targets[#context.allowed_targets + 1] = copy
        -- A copy of a master points at the master; a copy of a virtual copy
        -- also points at the master (LR does not chain virtual copies), so
        -- accept either relationship.
        local copyMaster = copy:getRawMetadata('masterPhoto')
        local sourceMaster = source
        if source:getRawMetadata('isVirtualCopy') then
            sourceMaster = source:getRawMetadata('masterPhoto')
        end
        if copyMaster ~= source and copyMaster ~= sourceMaster then
            error('Virtual-copy verification failed: master mismatch.')
        end
        sourceInfo, copyInfo = photoInfo(source), photoInfo(copy)
    end)
    local restored, uiContext = LrTasks.pcall(function() return UiContext.restore(context) end)
    if not restored then uiContext = UiContext.unavailable('restore_failed') end
    if not ok then
        error('create_virtual_copy phase=' .. phase .. ': ' .. tostring(failure)
            .. ' (type(copies)=' .. type(copies) .. '; ui_context=' .. Json.encode(uiContext) .. ')')
    end
    return {
        source = sourceInfo,
        copy = copyInfo,
        ui_context = uiContext,
    }
end

function Commands.set_copy_protection(params)
    local photo = findPhoto(params.photo_uuid)
    if not photo:getRawMetadata('isVirtualCopy') then error('Protection requires a virtual copy.') end
    if type(params.protected) ~= 'boolean' then error('protected must be boolean.') end
    CopyPolicy.setProtected(photo, params.protected)
    return { photo_uuid = params.photo_uuid, edit_protected = CopyPolicy.protected(photo) }
end

function Commands.native_mask(params)
    return NativeMasks.run(params, prepareVirtualCopySelection)
end

local function sameSettings(a, b)
    if type(a) ~= type(b) then return false end
    if type(a) ~= 'table' then return a == b end
    for key, value in pairs(a) do
        if not sameSettings(value, b[key]) then return false end
    end
    for key in pairs(b) do if a[key] == nil then return false end end
    return true
end

local function matchesWrittenValue(actual, value)
    if type(value) == 'number' then
        return type(actual) == 'number' and math.abs(actual - value) <= 1e-6
    end
    if type(value) == 'boolean' then
        return actual == value or actual == (value and 1 or 0)
    end
    return sameSettings(actual, value)
end

local function applyCandidateCore(params)
    if params.require_in_place_guard then
        Safety.authorize('apply_candidate', params, catalog():getPath())
    end
    local photo = findPhoto(params.photo_uuid)
    if not photo:getRawMetadata('isVirtualCopy') then
        error('apply_candidate only writes to virtual copies; refusing to touch a master photo.')
    end
    if CopyPolicy.protected(photo) then
        return { photo = photoInfo(photo), status = 'conflict',
                 code = 'copy_protected', applied = false }
    end
    if params.require_in_place_guard then
        if type(params.expected_settings_snapshot) ~= 'table' then
            error('In-place edits require a captured settings snapshot.')
        end
        local current = photo:getDevelopSettings() or {}
        local conflicts = {}
        if params.field_guard_v1 then
            -- Compare only the fields this partial patch will change.
            for key in pairs(params.settings or {}) do
                if not sameSettings(current[key], params.expected_settings_snapshot[key]) then
                    conflicts[#conflicts + 1] = key
                end
            end
        elseif not sameSettings(current, params.expected_settings_snapshot) then
            conflicts[1] = '*'
        end
        if #conflicts > 0 then
            table.sort(conflicts)
            return { photo = photoInfo(photo), status = 'conflict',
                     code = 'settings_changed', conflicts = conflicts, applied = false }
        end
    end
    local settings = params.settings
    if type(settings) ~= 'table' then
        error('apply_candidate requires a settings object.')
    end
    local clean = {}
    for key, value in pairs(settings) do
        if type(key) ~= 'string' or not string.match(key, '^[A-Za-z][A-Za-z0-9]*$') then
            error('Invalid setting name: ' .. tostring(key))
        end
        local ok, why = acceptableValue(key, value)
        if not ok then
            error('Setting ' .. key .. ': ' .. why)
        end
        if curveKeys[key] then
            if type(value) ~= 'table' or #value < 4 or #value > 32 or #value % 2 ~= 0 then
                error('Curve requires 2..16 x,y pairs.')
            end
            for i, point in ipairs(value) do
                if type(point) ~= 'number' or point ~= point or point < 0 or point > 255
                    or point ~= math.floor(point) then error('Invalid curve coordinate.') end
                if i % 2 == 1 and i > 1 and point <= value[i - 2] then
                    error('Curve x coordinates must increase.')
                end
            end
            if value[1] ~= 0 or value[#value - 1] ~= 255 then error('Curve must span 0..255.') end
            clean.ToneCurveName2012 = 'Custom'
        else
            if wbKeys[key] then clean.WhiteBalance = 'Custom' end
            local bounds = knownBounds[key]
            if bounds then
                if not isNumber(value) or value < bounds[1] or value > bounds[2] then
                    error('Setting out of bounds: ' .. key)
                end
            end
            -- 其余字段不做范围校验：类型已经在 acceptableValue 里查过。
        end
        clean[key] = value
    end

    local before = photo:getDevelopSettings() or {}
    -- Apply a partial SDK patch rather than replaying a full preset snapshot.
    -- A full preset can overwrite unrelated manual edits while Lightroom commits
    -- it asynchronously. The native mask path already uses this SDK method.
    if type(photo.applyDevelopSettings) ~= 'function' then
        error('Partial Develop SDK writes unavailable; no full-preset fallback was applied.')
    end
    photo:applyDevelopSettings(clean, 'ToneRelay: apply explicit settings')
    -- Commit/readback may lag the write gate. Observe it outside the gate;
    -- never resubmit the patch just because its readback is still pending.
    return {
        photo = photoInfo(photo),
        before = before,
        after = before,
        _photo = photo,
        _clean = clean,
    }
end

local skipSettleKeys = { WhiteBalance = true, ToneCurveName2012 = true }

local function settleMatchesExpected(snap, clean)
    for key, value in pairs(clean) do
        if not skipSettleKeys[key] then
            if not matchesWrittenValue(snap[key], value) then return false end
        end
    end
    return true
end

-- 关闭写闸门后观察一次完整设置。尚未看到提交值时标记 after_pending，
-- 后续回读由 Runtime 排队查询；不要占住这个串行 SDK 作业等待。
local function settleReadback(result)
    local photo = result._photo
    local clean = result._clean
    result._photo = nil
    result._clean = nil
    if not photo or not clean then
        return result
    end
    -- Sample once after the gate. Delayed or unsupported values must not
    -- occupy the serial Lightroom worker while Python is waiting to observe.
    result.after = photo:getDevelopSettings() or {}
    if not settleMatchesExpected(result.after, clean) then
        result.after_pending = true
    end
    return result
end

function Commands.apply_candidate(params)
    return settleReadback(withWriteGate('ToneRelay: apply candidate', 15, function()
        return applyCandidateCore(params)
    end))
end

local function resetToBaselineCore(params)
    local photo = findPhoto(params.photo_uuid)
    if not photo:getRawMetadata('isVirtualCopy') then
        error('reset_to_baseline only writes to virtual copies.')
    end
    CopyPolicy.requireEditable(photo)
    local baseline = State.baselines[params.photo_uuid]
    if not baseline then
        error('No captured baseline for this photo. Run capture_baseline first.')
    end
    local preset = LrApplication.addDevelopPresetForPlugin(_PLUGIN, 'ToneRelay baseline', baseline)
    photo:applyDevelopPreset(preset, _PLUGIN)
    return {
        photo = photoInfo(photo),
        settings = normalizedSettings(photo),
    }
end

function Commands.reset_to_baseline(params)
    return withWriteGate('ToneRelay: reset to baseline', 15, function()
        return resetToBaselineCore(params)
    end)
end

function Commands.export_preview(params)
    local photo = findPhoto(params.photo_uuid)
    -- long_edge 0 / 负数 / 缺省 = 全尺寸导出（不做尺寸约束）。
    local longEdge = tonumber(params.long_edge) or 0
    local constrain = longEdge > 0
    local handoff = params.handoff
    if handoff and (longEdge ~= 0 or (handoff ~= 'jpeg100' and handoff ~= 'tiff16')) then
        error('export_preview: invalid full-resolution handoff')
    end
    local tiff = handoff == 'tiff16'
    local exportDir = params.output_dir
    if type(exportDir) ~= 'string' or exportDir == '' then
        error('export_preview requires output_dir (managed by the lr-ops service).')
    end
    LrFileUtils.createAllDirectories(exportDir)
    local exportSession = LrExportSession {
        photosToExport = { photo },
        exportSettings = {
            LR_collisionHandling = 'overwrite',
            LR_export_bitDepth = tiff and 16 or '8',
            LR_export_colorSpace = 'sRGB',
            LR_export_destinationType = 'specificFolder',
            LR_export_destinationPathPrefix = exportDir,
            LR_export_useSubfolder = false,
            LR_export_videoFileHandling = 'exclude',
            LR_format = tiff and 'TIFF' or 'JPEG',
            LR_jpeg_quality = handoff == 'jpeg100' and 1 or 0.9,
            LR_tiff_compressionMethod = tiff and 'compressionMethod_None' or nil,
            LR_metadata_keywordOptions = 'lightroomHierarchical',
            LR_outputSharpeningOn = false,
            LR_reimportExportedPhoto = false,
            LR_renamingTokensOn = false,
            LR_size_doConstrain = constrain,
            LR_size_maxHeight = math.max(longEdge, 1),
            LR_size_resizeType = 'longEdge',
            LR_size_units = 'pixels',
            LR_useWatermark = false,
        },
    }
    local outputPath = ExportResult.render(exportSession, photo, exportDir, tiff)
    return {
        photo = photoInfo(photo),
        output_path = outputPath,
        handoff = handoff,
        long_edge = longEdge,
        color_space = 'sRGB',
    }
end

-- Fast read-only preview for an already catalogued photo. This deliberately
-- does not create a virtual copy, invoke LrExportSession, or import bytes. LR
-- serves the cached JPEG thumbnail through the SDK callback; the bridge owns
-- the output directory and returns the bytes by output_ref.
-- Gate-free core; the solo wrapper below holds one read gate around the whole
-- body (previously two separate gates), and a batch run reuses that wrapper.
-- requestJpegThumbnail itself keeps its own callback protocol either way.
local function jpegThumbnailCore(params)
    local photo = findPhoto(params.photo_uuid)
    local size = tonumber(params.size) or 1024
    if size ~= size or size == math.huge or size == -math.huge then
        error('request_jpeg_thumbnail size must be finite.')
    end
    size = math.floor(size)
    if size < 64 or size > 2048 then
        error('request_jpeg_thumbnail size must be 64..2048.')
    end
    local outputDir = params.output_dir
    if type(outputDir) ~= 'string' or outputDir == '' then
        error('request_jpeg_thumbnail requires output_dir (managed by lr-ops).')
    end
    LrFileUtils.createAllDirectories(outputDir)

    local jpegData
    local callbackReason
    local callbackFired = false
    local thumbnailRequest
    local ok, failure = LrTasks.pcall(function()
        thumbnailRequest = photo:requestJpegThumbnail(size, size, function(jpeg, reason)
            callbackReason = reason
            jpegData = jpeg
            callbackFired = true
        end)
    end)
    if not ok then
        error('request_jpeg_thumbnail phase=request: ' .. tostring(failure))
    end
    -- SDK sleeps can overrun heavily when Lightroom is in the background.
    -- Keep the iteration bound as well, since os.time has second precision.
    local deadline = os.time() + 4
    local waited = 0
    while not callbackFired and waited < 3 and os.time() < deadline do
        LrTasks.sleep(0.05)
        waited = waited + 0.05
    end
    -- The SDK requires callers to retain this request object until the
    -- callback fires. Release it only after the callback or our own timeout.
    thumbnailRequest = nil
    if not callbackFired then
        error('TRLR_THUMBNAIL_CALLBACK_TIMEOUT: request_jpeg_thumbnail timed out waiting for the Lightroom callback.')
    end
    if jpegData == nil then
        error('TRLR_FAST_THUMBNAIL_UNAVAILABLE: request_jpeg_thumbnail unavailable (callback='
            .. tostring(callbackReason)
            .. ', fired=' .. tostring(callbackFired) .. '). Build Standard previews in Lightroom.')
    end
    if type(jpegData) ~= 'string' then
        error('request_jpeg_thumbnail returned an invalid callback payload type: '
            .. type(jpegData))
    end
    if #jpegData < 3 then
        error('request_jpeg_thumbnail returned truncated JPEG bytes (' .. #jpegData .. ').')
    end
    local b1, b2, b3 = jpegData:byte(1), jpegData:byte(2), jpegData:byte(3)
    if b1 ~= 0xFF or b2 ~= 0xD8 or b3 ~= 0xFF then
        error(string.format('request_jpeg_thumbnail returned non-JPEG bytes (%02X %02X %02X)', b1, b2, b3))
    end
    local orientation = photo:getRawMetadata('orientation')
    local outputPath = LrPathUtils.child(outputDir, tostring(params.photo_uuid) .. '.jpg')
    if LrFileUtils.exists(outputPath) then
        LrFileUtils.delete(outputPath)
    end
    local wrote = true
    if LrFileUtils.writeFile then
        wrote = LrFileUtils.writeFile(outputPath, jpegData) ~= false
    else
        local handle, openError = io.open(outputPath, 'wb')
        if not handle then
            error('request_jpeg_thumbnail could not open output: ' .. tostring(openError))
        end
        local okWrite, writeError = handle:write(jpegData)
        handle:close()
        wrote = okWrite ~= nil
        if not wrote then
            error('request_jpeg_thumbnail could not write output: ' .. tostring(writeError))
        end
    end
    if not wrote or not LrFileUtils.exists(outputPath) then
        error('request_jpeg_thumbnail failed to write output file: ' .. outputPath)
    end
    return {
        photo = photoInfo(photo),
        output_path = outputPath,
        requested_size = size,
        orientation = orientation,
        method = 'requestJpegThumbnail',
        purpose = 'fast',
        freshness = 'unverified',
        color_space = 'unknown',
        callback_fired = callbackFired,
    }
end

function Commands.request_jpeg_thumbnail(params)
    local result
    catalog():withReadAccessDo(function()
        result = jpegThumbnailCore(params)
    end)
    return result
end

-- ---------------------------------------------------------------------------
-- command_batch: many commands, one queue item, no interleaving.
--
-- The bridge's queue is strictly serial, but a *logical* operation (read back
-- + create copy + write + render) used to span several queue items, and another
-- caller's jobs could slip in between. run_batch executes one such item's
-- command list in order and stops at the first failure.
--
-- Gate discipline: LR's SDK forbids nested catalog write gates, so the cores
-- above never open their own. Here, a maximal run of CONSECUTIVE write-gated
-- commands shares a single withWriteAccessDo; read-gated commands get one
-- read gate each; everything else runs bare, exactly as on the solo path.
-- create_virtual_copy is deliberately NOT write-gated (see its comment: LR
-- 15.4.1 fails createVirtualCopies inside a write gate), which is why gating
-- is per-run rather than one gate around the whole batch.
-- ---------------------------------------------------------------------------

Commands.BATCH_WRITE_GATED = {
    import_photo = true, import_photos = true,
    apply_candidate = true, reset_to_baseline = true,
}
Commands.BATCH_READ_GATED = { request_jpeg_thumbnail = true }

-- Gate-free entry points for every batchable command. Bare commands map to
-- their public function; gated commands map to the core. command_batch itself
-- is absent, so a nested batch reports "unknown command" instead of recursing.
Commands._cores = {
    probe_client = Commands.probe_client,
    list_develop_presets = Commands.list_develop_presets,
    get_develop_preset = Commands.get_develop_preset,
    compare_develop_presets = Commands.compare_develop_presets,
    get_selection = Commands.get_selection,
    get_current_folder = Commands.get_current_folder,
    list_photos = Commands.list_photos,
    search_photos = Commands.search_photos,
    list_catalog_folders = Commands.list_catalog_folders,
    list_folder_photos = Commands.list_folder_photos,
    capture_baseline = Commands.capture_baseline,
    get_develop_state = Commands.get_develop_state,
    get_develop_snapshot = Commands.get_develop_snapshot,
    select_photo = Commands.select_photo,
    create_virtual_copy = Commands.create_virtual_copy,
    export_preview = Commands.export_preview,
    import_photo = importPhotoCore,
    import_photos = importPhotosCore,
    apply_candidate = applyCandidateCore,
    reset_to_baseline = resetToBaselineCore,
    request_jpeg_thumbnail = jpegThumbnailCore,
}

local function entryParams(entry)
    if type(entry) == 'table' and type(entry.params) == 'table' then
        return entry.params
    end
    return {}
end

-- Returns { results = [...] } on success, or
-- { results = <so far>, failed_at_index = n, error = msg } on the first
-- failure. Each result entry is { command = name, ok = true, data = ... }.
-- Writes committed before the failure stay committed -- a catalog gate is not
-- a transaction -- so the caller must treat failed_at_index as authoritative.
function Commands.run_batch(entries)
    local results = {}
    local index = 1
    while index <= #entries do
        local entry = entries[index]
        local name = type(entry) == 'table' and entry.command or nil
        if type(name) ~= 'string' or Commands._cores[name] == nil then
            return {
                results = results,
                failed_at_index = index,
                error = 'Unknown command in batch at index ' .. tostring(index) .. ': ' .. tostring(name),
            }
        end
        if Commands.BATCH_WRITE_GATED[name] then
            local stop = index
            while stop < #entries do
                local nextEntry = entries[stop + 1]
                if type(nextEntry) ~= 'table' or not Commands.BATCH_WRITE_GATED[nextEntry.command] then
                    break
                end
                stop = stop + 1
            end
            local failure = nil
            local writeResult = catalog():withWriteAccessDo(
                'ToneRelay: command batch',
                function()
                    for i = index, stop do
                        local e = entries[i]
                        local ok, res = LrTasks.pcall(function()
                            return Commands._cores[e.command](entryParams(e))
                        end)
                        if not ok then
                            failure = { index = i, error = tostring(res) }
                            return
                        end
                        results[#results + 1] = { command = e.command, ok = true, data = res }
                    end
                end,
                { timeout = 30 }
            )
            if failure then
                -- 闸门已因 closure 返回而关闭：先 settle 已写入的条目，摘掉内部字段。
                for i = index, stop do
                    local r = results[i]
                    if r and r.ok and type(r.data) == 'table' and r.data._photo ~= nil then
                        settleReadback(r.data)
                    end
                end
                return { results = results, failed_at_index = failure.index, error = failure.error }
            end
            if writeResult ~= nil and writeResult ~= 'executed' then
                return {
                    results = results,
                    failed_at_index = index,
                    error = 'Catalog write did not execute (result: ' .. tostring(writeResult) .. ').',
                }
            end
            -- 闸门已提交：对这批里的 apply_candidate 逐条做闸门外回读轮询，
            -- 并摘掉 _photo/_clean 内部字段。
            for i = index, stop do
                local r = results[i]
                if r and r.ok and type(r.data) == 'table' and r.data._photo ~= nil then
                    settleReadback(r.data)
                end
            end
            index = stop + 1
        elseif Commands.BATCH_READ_GATED[name] then
            local ok, res = LrTasks.pcall(function()
                local out
                catalog():withReadAccessDo(function()
                    out = Commands._cores[name](entryParams(entry))
                end)
                return out
            end)
            if not ok then
                return { results = results, failed_at_index = index, error = tostring(res) }
            end
            results[#results + 1] = { command = name, ok = true, data = res }
            index = index + 1
        else
            local ok, res = LrTasks.pcall(function()
                return Commands._cores[name](entryParams(entry))
            end)
            if not ok then
                return { results = results, failed_at_index = index, error = tostring(res) }
            end
            results[#results + 1] = { command = name, ok = true, data = res }
            index = index + 1
        end
    end
    return { results = results }
end

return Commands
