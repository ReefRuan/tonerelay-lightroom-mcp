-- Offline Lightroom SDK mocks only: no Python Bridge, Catalog or real HTTP.
-- Run with: luajit bridge-lifecycle-test.lua <plugin-dir>
local plugin = assert(arg[1], 'plugin directory required')
package.path = plugin .. '/?.lua;' .. package.path
local Json = dofile(plugin .. '/Json.lua')
local nativeCoroutine = coroutine

local function harness(options)
    options = options or {}
    if options.missingCoroutineStatus then
        -- Match the Lightroom runtime shape implicated by the field-nil error:
        -- task scheduling still provides running(), but status() is absent.
        _G.coroutine = { running = nativeCoroutine.running }
    else
        _G.coroutine = nativeCoroutine
    end
    local h = { state = dofile(plugin .. '/State.lua'), tasks = {}, results = {},
        gets = 0, posts = 0, writes = 0, authorized = 0, bezels = {}, prefs = options.prefs or {} }
    _G._PLUGIN = { path = '/mock/plugin' }
    _G.import = function(name)
        if name == 'LrDialogs' then return {
            showBezel = function(message) h.bezels[#h.bezels + 1] = message end,
        } end
        if name == 'LrFileUtils' then return { exists = function() return false end } end
        if name == 'LrPrefs' then return { prefsForPlugin = function() return h.prefs end } end
        if name == 'LrPathUtils' then return { child = function(a, b) return a .. '/' .. b end } end
        if name == 'LrLogger' then
            return function() return { enable = function() end, trace = function() end } end
        end
        if name == 'LrTasks' then return {
            pcall = pcall,
            startAsyncTask = function(fn) h.tasks[#h.tasks + 1] = nativeCoroutine.create(fn) end,
            sleep = function()
                if h.failSleep then h.failSleep = false; error('task sleep failed') end
                nativeCoroutine.yield('sleep')
            end,
        } end
        if name == 'LrHttp' then return {
            get = function()
                h.gets = h.gets + 1
                if h.unavailable then error('mock Bridge unavailable') end
                local job = h.job
                h.job = nil
                if h.suspendClaim then h.suspendClaim = false; nativeCoroutine.yield('claim') end
                return job and Json.encode(job) or '', {}
            end,
            post = function(url, body)
                h.posts = h.posts + 1
                if url:find('/result', 1, true) then
                    if h.suspendResult then h.suspendResult = false; nativeCoroutine.yield('result') end
                    if h.failResult then error('mock result unavailable') end
                    h.results[#h.results + 1] = Json.decode(body)
                end
                return '{"ok":true}', {}
            end,
        } end
        if name == 'LrApplication' then return { activeCatalog = function()
            return { getPath = function() return '/mock/disposable.lrcat' end }
        end } end
        error('unexpected SDK import ' .. name)
    end
    package.loaded.State = h.state
    package.loaded.Json = Json
    package.loaded.Safety = {
        authorize = function() h.authorized = h.authorized + 1 end,
        catalogIdentity = function() return 'catalog-md5-v1:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa' end,
    }
    package.loaded.Commands = { apply_settings = function()
        h.writes = h.writes + 1
        if h.suspendWrite then h.suspendWrite = false; nativeCoroutine.yield('write') end
        return { applied = true }
    end }
    h.bridge = dofile(plugin .. '/Bridge.lua')
    package.loaded.Bridge = h.bridge
    function h:init() dofile(plugin .. '/AutoStart.lua'); return self.tasks[#self.tasks] end
    function h:startMenu() dofile(plugin .. '/StartBridge.lua'); return self.tasks[#self.tasks] end
    function h:shutdown() dofile(plugin .. '/Shutdown.lua') end
    function h:jobNext()
        self.job = { job_id = 'mock-claimed', command = 'apply_settings', params = {} }
    end
    return h
end

local function resume(task, expected)
    local ok, value = nativeCoroutine.resume(task)
    assert(ok, value)
    assert(value == expected, 'unexpected yield: ' .. tostring(value))
end

-- LR may start before a separately managed Bridge. Failure remains retryable;
-- disabling and re-enabling never leaves a stale running flag with no task.
local h = harness()
h.unavailable = true
local old = h:init()
assert(h.gets == 0 and h.posts == 0, 'plugin init performed synchronous HTTP')
resume(old, 'sleep')
assert(h.state.bridgeRunning and h.state.bridgeLastError:find('unavailable', 1, true))
local networkAtShutdown = h.gets + h.posts
h:shutdown()
assert(not h.state.bridgeRunning and h.state.bridgeTask == nil)
assert(h.gets + h.posts == networkAtShutdown, 'shutdown performed synchronous HTTP')
local current = h:init()
resume(old)
assert(nativeCoroutine.status(old) == 'dead', 'disabled loop resumed polling')
h.unavailable = false
h:jobNext()
resume(current, 'sleep')
assert(h.writes == 1 and h.authorized == 1 and #h.results == 1,
    'late Bridge recovery failed to execute through Safety')
h:shutdown(); resume(current)
assert(h.state.bridgeTask == nil and h.state.bridgeOperationTask == nil)

-- Forced lifecycle init retires even a scheduled task that Lightroom never ran.
h = harness()
old = h:init()
current = h:init()
resume(old)
assert(h.gets == 0 and h.posts == 0, 'superseded scheduled init performed HTTP')
resume(current, 'sleep')
h:shutdown(); resume(current)

-- Sticky state, and a known dead coroutine, are both recoverable via menu start.
h = harness()
h.state.bridgeRunning = true
h.bridge.start()
assert(#h.tasks == 1, 'a bare stale running flag prevented task creation')
resume(h.tasks[1], 'sleep'); h:shutdown(); resume(h.tasks[1])
local dead = nativeCoroutine.create(function() end)
resume(dead)
h.state.bridgeRunning = true
h.state.bridgeTask = { thread = dead }
h.state.bridgeOperationTask = { thread = dead, generation = -1 }
h.state.bridgeOperationGeneration = -1
h.bridge.start()
resume(h.tasks[2], 'sleep')
assert(h.gets == 2 and h.writes == 0 and h.state.bridgeOperationTask == nil,
    'dead task retained the claim lock or replayed an unknown operation')
h:shutdown(); resume(h.tasks[2])

-- Unexpected task exit releases liveness state and can be started again.
h = harness()
h.failSleep = true
old = h:init()
resume(old)
assert(nativeCoroutine.status(old) == 'dead' and not h.state.bridgeRunning
    and h.state.bridgeTask == nil and h.state.bridgeOperationTask == nil,
    'task failure retained running/operation state')
h.bridge.start()
resume(h.tasks[2], 'sleep')
h:shutdown(); resume(h.tasks[2])

-- Lightroom may provide coroutine.running() without coroutine.status(). The
-- actual menu entry must still return a status line and avoid duplicate loops.
h = harness({ missingCoroutineStatus = true })
old = h:startMenu()
local menuTask = h.state.bridgeTask
assert(#h.tasks == 1 and h.bezels[1] == 'Lightroom polling http://127.0.0.1:17777',
    'StartBridge menu failed when coroutine.status is absent')
resume(old, 'sleep')
h.bridge.start()
assert(#h.tasks == 1 and h.bridge.statusLine() == 'Lightroom polling http://127.0.0.1:17777',
    'missing coroutine.status created a duplicate poller or status error')
h:shutdown(); resume(old)
assert(menuTask.lifecycleState == 'finished' and h.state.bridgeOperationTask == nil,
    'missing coroutine.status prevented normal task retirement')

-- A known in-flight operation stays serialized while status() is unavailable.
h = harness({ missingCoroutineStatus = true })
h:jobNext(); h.suspendWrite = true
old = h:startMenu()
resume(old, 'write')
local inFlightOwner = h.state.bridgeOperationTask
assert(inFlightOwner == h.state.bridgeTask and inFlightOwner.lifecycleState == 'running',
    'write was not represented by a live task token')
h:shutdown()
assert(h.state.bridgeOperationTask == inFlightOwner,
    'stop released a live operation token without coroutine.status')
current = h:init()
local getsBeforeReplacement = h.gets
resume(current, 'sleep')
assert(h.gets == getsBeforeReplacement and h.state.bridgeOperationTask == inFlightOwner,
    'replacement poller crossed a live operation token')
resume(old)
assert(nativeCoroutine.status(old) == 'dead' and h.writes == 1 and #h.results == 1
    and h.state.bridgeOperationTask == nil,
    'claimed write did not finish exactly once and release its own token')
resume(current, 'sleep')
assert(h.gets == getsBeforeReplacement + 1 and h.writes == 1 and #h.results == 1,
    'replacement replayed the completed write')
h:shutdown(); resume(current)

-- Missing status plus an unmarked task is unknown, never dead. Keep its token
-- through both a normal start request and stop cleanup; do not claim work.
h = harness({ missingCoroutineStatus = true })
local unknownThread = nativeCoroutine.create(function() end)
resume(unknownThread)
local unknownOwner = { thread = unknownThread, generation = -1 }
h.state.bridgeRunning = true
h.state.bridgeTask = unknownOwner
h.state.bridgeOperationTask = unknownOwner
h.state.bridgeOperationGeneration = -1
h.bridge.start()
assert(#h.tasks == 0 and h.bridge.statusLine() == 'Lightroom polling status unknown.',
    'unknown task state was treated as dead or reported as stopped')
h.bridge.start(true)
current = h.tasks[1]
resume(current, 'sleep')
assert(h.gets == 0 and h.writes == 0 and h.state.bridgeOperationTask == unknownOwner,
    'replacement claimed work after unknown liveness')
h:shutdown()
assert(h.state.bridgeOperationTask == unknownOwner,
    'stop released an unknown operation token')
resume(current)
assert(h.state.bridgeOperationTask == unknownOwner,
    'retiring an unrelated loop cleared an unknown operation token')
local finishedOwner = { lifecycleState = 'finished' }
h.state.bridgeOperationTask = finishedOwner
h.bridge.stop()
assert(h.state.bridgeOperationTask == nil,
    'known finished task did not release its operation token without coroutine.status')

-- Every yielding claim/write/result boundary serializes old and new lifecycles.
-- Claimed work finishes once; no unknown job is re-submitted by a replacement.
for _, boundary in ipairs({ 'claim', 'write', 'result' }) do
    h = harness()
    h:jobNext()
    if boundary == 'claim' then h.suspendClaim = true end
    if boundary == 'write' then h.suspendWrite = true end
    if boundary == 'result' then h.suspendResult = true end
    old = h:init()
    resume(old, boundary)
    h:shutdown()
    current = h:init()
    local getsBefore = h.gets
    resume(current, 'sleep')
    assert(h.gets == getsBefore, 'replacement claimed while old ' .. boundary .. ' was in flight')
    resume(old)
    assert(h.writes == 1 and h.authorized == 1 and #h.results == 1,
        'in-flight ' .. boundary .. ' did not finish exactly once through Safety')
    assert(nativeCoroutine.status(old) == 'dead' and h.state.bridgeRunning,
        'retired task cleared the new lifecycle')
    resume(current, 'sleep')
    assert(h.gets == getsBefore + 1 and h.writes == 1 and #h.results == 1,
        'replacement replayed retired ' .. boundary .. ' work')
    h:shutdown(); resume(current)
end

-- An old result's failure must not overwrite the current lifecycle diagnostic.
h = harness()
h:jobNext(); h.suspendResult = true
old = h:init()
resume(old, 'result')
h:shutdown(); current = h:init()
h.state.bridgeLastError = 'new lifecycle diagnostic'
h.failResult = true
resume(old)
assert(h.state.bridgeLastError == 'new lifecycle diagnostic',
    'retired result failure replaced the new lifecycle diagnostic')
resume(current, 'sleep')
h:shutdown(); resume(current)

-- Reopening Lightroom loads only the saved receipt and advances the poller
-- incarnation. The old SDK write is not invoked in the new process.
local prefs = {}
h = harness({prefs = prefs})
h:jobNext()
h.failResult = true
old = h:init()
resume(old, 'sleep')
assert(h.writes == 1 and prefs.bridgeResultOutbox['mock-claimed'])
assert(prefs.bridgePollerEpoch == 1)
h:shutdown(); resume(old)
h = harness({prefs = prefs})
current = h:init()
resume(current, 'sleep')
assert(h.writes == 0 and #h.results == 1)
assert(next(prefs.bridgeResultOutbox) == nil and prefs.bridgePollerEpoch == 2)
h:shutdown(); resume(current)
_G.coroutine = nativeCoroutine
print('Bridge lifecycle regression passed (offline SDK mocks)')
