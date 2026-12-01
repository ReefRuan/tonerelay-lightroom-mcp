-- Explicit flags are per Catalog/UUID; labels do not grant or deny edits.
local plugin = assert(arg[1], 'plugin directory required')
package.path = plugin .. '/?.lua;' .. package.path
local prefs, catalogPath = {}, '/catalog-a.lrcat'
import = function(name)
    if name == 'LrPrefs' then return {prefsForPlugin=function() return prefs end} end
    if name == 'LrApplication' then return {activeCatalog=function()
        return {getPath=function() return catalogPath end} end} end
    error(name)
end
local Policy = require 'CopyPolicy'
local photo = {name='归档-勿改'}
function photo:getFormattedMetadata() return self.name end
function photo:getRawMetadata(key) if key == 'uuid' then return 'copy' end end
assert(not Policy.protectedName(photo.name))
Policy.requireEditable(photo)
Policy.setProtected(photo, true)
photo.name='Renamed'
assert(not pcall(Policy.requireEditable, photo))
catalogPath='/catalog-b.lrcat'
Policy.requireEditable(photo)
catalogPath='/catalog-a.lrcat'
Policy.setProtected(photo, false)
Policy.requireEditable(photo)
prefs.explicitCopyProtection = {
    ['/CATALOG-A.lrcat\ncopy'] = true,
    ['/catalog-b.lrcat\ncopy'] = true,
}
assert(Policy.protected(photo), 'legacy protection should survive a case change')
Policy.setProtected(photo, false)
catalogPath='/CATALOG-A.lrcat'
Policy.requireEditable(photo)
Policy.setProtected(photo, true)
catalogPath='/catalog-a.lrcat'
assert(Policy.protected(photo), 'canonical protection should survive a case change')
catalogPath='/catalog-b.lrcat'
assert(Policy.protected(photo), 'other Catalog legacy protection should remain')
print('copy-policy-test: passed')
