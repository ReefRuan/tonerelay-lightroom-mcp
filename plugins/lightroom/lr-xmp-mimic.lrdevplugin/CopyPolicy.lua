-- Explicit per-Catalog copy protection; names are display metadata only.
local LrApplication = import 'LrApplication'
local LrPrefs = import 'LrPrefs'
local Safety = require 'Safety'
local Policy = {}
function Policy.name(photo)
    return photo.getFormattedMetadata and (photo:getFormattedMetadata('copyName') or '') or ''
end
function Policy.protectedName(name) return false end
local function scope(photo)
    local identity = Safety.catalogIdentity(LrApplication.activeCatalog():getPath())
    local uuid = photo:getRawMetadata('uuid')
    if identity == '' or type(uuid) ~= 'string' or uuid == '' then
        error('Copy protection requires a Catalog identity and photo UUID.')
    end
    return identity, uuid
end

local function matchesLegacy(key, identity, uuid)
    if type(key) ~= 'string' then return false end
    local path, savedUuid = string.match(key, '^(.*)\n([^\n]+)$')
    return savedUuid == uuid and Safety.catalogIdentity(path) == identity
end

function Policy.protected(photo)
    local identity, uuid = scope(photo)
    local prefs = LrPrefs.prefsForPlugin()
    local flags = prefs.explicitCopyProtectionV2 or {}
    if flags[identity .. '\n' .. uuid] == true then return true end
    for key, protected in pairs(prefs.explicitCopyProtection or {}) do
        if protected == true and matchesLegacy(key, identity, uuid) then return true end
    end
    return false
end
function Policy.setProtected(photo, value)
    local identity, uuid = scope(photo)
    local prefs = LrPrefs.prefsForPlugin()
    local flags = {}
    for key, protected in pairs(prefs.explicitCopyProtectionV2 or {}) do flags[key] = protected end
    local key = identity .. '\n' .. uuid
    -- Record protection before removing the legacy entry. During an unlock
    -- remove legacy aliases first so a partial update leaves the copy guarded.
    if value then
        flags[key] = true
        prefs.explicitCopyProtectionV2 = flags
    end
    local legacy = {}
    for savedKey, protected in pairs(prefs.explicitCopyProtection or {}) do
        if not matchesLegacy(savedKey, identity, uuid) then legacy[savedKey] = protected end
    end
    prefs.explicitCopyProtection = legacy
    if not value then
        flags[key] = nil
        prefs.explicitCopyProtectionV2 = flags
    end
end
function Policy.requireEditable(photo)
    if Policy.protected(photo) then error('Virtual copy explicitly protected; refusing Develop writes.') end
end
return Policy
