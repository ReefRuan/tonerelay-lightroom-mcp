-- Partial SDK updates preserve unrelated white balance and manual edits.
local plugin = assert(arg[1], 'plugin directory required')
package.path = plugin .. '/?.lua;' .. package.path
local function clone(value)
    local result = {}; for key, item in pairs(value) do result[key] = item end; return result
end
local initial = { Exposure2012 = 0, Temperature = 6150, Tint = 17,
    WhiteBalance = 'As Shot', GrainAmount = 28, CameraProfile = 'Camera NT',
    ToneCurveName2012 = 'Custom', ToneCurvePV2012 = {0, 0, 255, 255} }
local photo = { settings = clone(initial), virtual = true, copyName = 'TRLR' }
function photo:getDevelopSettings() return self.settings end
function photo:getRawMetadata(key)
    if key == 'isVirtualCopy' then return self.virtual end
    if key == 'uuid' then return 'copy' end
    if key == 'dimensions' then return {} end
end
function photo:getFormattedMetadata(key) if key == 'copyName' then return self.copyName end return '' end
function photo:applyDevelopSettings(settings)
    for key, value in pairs(settings) do self.settings[key] = value end
end

local catalog = {}
function catalog:getPath() return '/catalog.lrcat' end
function catalog:findPhotoByUuid() return photo end
local renameOnWrite = false
function catalog:withWriteAccessDo(_, callback)
    if renameOnWrite then photo.copyName = 'Renamed by user'; renameOnWrite = false end
    callback(); return 'executed'
end
local copyPolicyPrefs = {}
import = function(name)
    if name == 'LrPrefs' then return {prefsForPlugin=function() return copyPolicyPrefs end} end
    if name == 'LrApplication' then return {
        activeCatalog = function() return catalog end,
        addDevelopPresetForPlugin = function(_, _, settings) return settings end,
    } end
    if name == 'LrTasks' then return { pcall = pcall, sleep = function() end } end
    return {}
end
package.loaded.Safety = {
    authorize=function(command) assert(command == 'apply_candidate') end,
    catalogIdentity=function(path) assert(path == '/catalog.lrcat'); return 'authorized' end,
}
local Commands = assert(loadfile(plugin .. '/Commands.lua'))()
Commands.apply_candidate { photo_uuid = 'copy', settings = { Exposure2012 = 0.35 } }
assert(photo.settings.Temperature == 6150 and photo.settings.Tint == 17 and photo.settings.WhiteBalance == 'As Shot',
    'exposure-only patches must preserve RAW white balance')
assert(photo.settings.GrainAmount == 28 and photo.settings.CameraProfile == 'Camera NT'
    and photo.settings.ToneCurveName2012 == 'Custom', 'unrequested develop values must survive')
photo.settings = clone(initial)
Commands.apply_candidate { photo_uuid = 'copy', settings = { Tint = 23 } }
assert(photo.settings.Temperature == 6150 and photo.settings.Tint == 23 and photo.settings.WhiteBalance == 'Custom',
    'a single WB-axis patch must retain the other axis')
photo.settings = { Exposure2012 = 0, IncrementalTemperature = 12, IncrementalTint = -9, WhiteBalance = 'Custom' }
Commands.apply_candidate { photo_uuid = 'copy', settings = { Exposure2012 = 0.5 } }
assert(photo.settings.IncrementalTemperature == 12 and photo.settings.IncrementalTint == -9,
    'rendered-file relative WB must also survive')
photo.virtual = false
assert(not pcall(Commands.apply_candidate, { photo_uuid = 'copy', settings = { Exposure2012 = 1 } }),
    'the existing master protection must remain enforced')
photo.virtual = true
photo.settings = clone(initial)
local expected = clone(initial)
photo.settings.Exposure2012 = 0.7
local rejected = Commands.apply_candidate { photo_uuid = 'copy',
    settings = { Exposure2012 = 1 }, require_in_place_guard = true,
    expected_settings_snapshot = expected }
assert(rejected.status == 'conflict' and rejected.applied == false,
    'stale snapshot must be rejected inside the write gate without an unknown write')
assert(photo.settings.Exposure2012 == 0.7, 'stale edits must not overwrite later user changes')
expected = clone(photo.settings)
Commands.apply_candidate { photo_uuid = 'copy', settings = { Exposure2012 = 0.8 },
    require_in_place_guard = true, expected_settings_snapshot = expected, expected_copy_name = 'TRLR' }
assert(photo.settings.Exposure2012 == 0.8, 'fresh snapshot must edit the same virtual copy')
expected = clone(photo.settings)
local protectedBefore = clone(photo.settings)
photo.copyName = '交付版-勿改'
require('CopyPolicy').setProtected(photo, true)
local protected = Commands.apply_candidate { photo_uuid = 'copy',
    settings = { Exposure2012 = 0.9 }, require_in_place_guard = true,
    expected_settings_snapshot = expected, expected_copy_name = photo.copyName }
assert(protected.status == 'conflict' and protected.code == 'copy_protected'
    and protected.applied == false, 'explicit protection must reject inside the real command gate')
assert(photo.settings.Exposure2012 == protectedBefore.Exposure2012, 'protected copy must remain unchanged')
require('CopyPolicy').setProtected(photo, false)
photo.copyName = 'TRLR'
renameOnWrite = true
local renamed = Commands.apply_candidate { photo_uuid = 'copy',
    settings = { Exposure2012 = 0.9 }, require_in_place_guard = true,
    expected_settings_snapshot = expected, expected_copy_name = 'TRLR' }
assert(renamed.status ~= 'conflict' and photo.settings.Exposure2012 == 0.9,
    'ordinary renames must not block an exact UUID edit')
local observed = clone(photo.settings)
photo.settings.Temperature = 5000
local merged = Commands.apply_candidate { photo_uuid='copy', settings={Exposure2012=1.1},
    require_in_place_guard=true, field_guard_v1=true, expected_settings_snapshot=observed }
assert(merged.status ~= 'conflict' and photo.settings.Temperature == 5000,
    'disjoint user white-balance edits must survive an exposure patch')
photo.settings.Exposure2012=1.3
local conflict = Commands.apply_candidate { photo_uuid='copy', settings={Exposure2012=1.4},
    require_in_place_guard=true, field_guard_v1=true, expected_settings_snapshot=observed }
assert(conflict.status == 'conflict' and conflict.conflicts[1] == 'Exposure2012'
    and photo.settings.Exposure2012 == 1.3, 'same-field user edits must not be overwritten')
print('white-balance-patch-test: passed')
