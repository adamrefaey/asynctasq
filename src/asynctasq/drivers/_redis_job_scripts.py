"""Standalone Redis scripts for the durable preview.

The hash holds authoritative jobs, payloads, results and keyed submissions. Indexes can be
repaired after a partial script. A ready score may be early, but must never exceed the
job's authoritative availability. A terminal job is indexed before it becomes terminal.
"""

_JOBS = """
local records = KEYS[1]
local finished = KEYS[2]
local ready = KEYS[3]
local time = redis.call('TIME')
local now = tonumber(time[1]) * 1000 + math.floor(tonumber(time[2]) / 1000)

local function check_index(key)
    local kind = redis.call('TYPE', key).ok
    if kind ~= 'none' and kind ~= 'zset' then error('Invalid durable Redis index type') end
end

local function load(id)
    local packed = redis.call('HGET', records, 'j:' .. id)
    if packed then return cmsgpack.unpack(packed) end
end

local function save(id, job)
    local packed = cmsgpack.pack(job)
    redis.call('HSET', records, 'j:' .. id, packed)
    return packed
end

local function active(job)
    return job.status == 'queued' or job.status == 'running'
end

local function release(job)
    job.token, job.deadline, job.cancellable, job.cancel_requested = nil, nil, nil, nil
end

local function settle(id, job, status, code, summary, result)
    check_index(ready)
    check_index(finished)
    -- Make a stale index entry immediately repairable even for a cancelled delayed job.
    redis.call('ZADD', ready, 'LT', now, id)
    redis.call('ZADD', finished, now, id)
    release(job)
    job.status, job.finished, job.error_code, job.error_message = status, now, code, summary
    local packed = cmsgpack.pack(job)
    if result ~= nil then
        redis.call('HSET', records, 'j:' .. id, packed, 'r:' .. id, result)
    else
        redis.call('HSET', records, 'j:' .. id, packed)
    end
    redis.call('ZREM', ready, id)
    return packed
end
"""

SUBMIT = (
    _JOBS
    + """
local id, metadata, payload = ARGV[1], ARGV[2], ARGV[3]
local job = cmsgpack.unpack(metadata)
local previous = job.key and redis.call('HGET', records, job.key)
if previous then
    local existing = load(previous)
    if not existing then error('Inconsistent durable Redis submission key') end
    if existing.fingerprint ~= job.fingerprint then return false end
    return {previous, 0}
end
if load(id) then return {id, 0} end
check_index(ready)
job.created, job.available = now, now + job.delay * 1000
job.delay = nil
-- Index first. A failed write can leave an orphaned index entry, never an invisible job.
redis.call('ZADD', ready, job.available, id)
local packed = cmsgpack.pack(job)
if job.key then
    redis.call('HSET', records, 'j:' .. id, packed, 'p:' .. id, payload, job.key, id)
else
    redis.call('HSET', records, 'j:' .. id, packed, 'p:' .. id, payload)
end
return {id, 1}
"""
)

CLAIM = (
    _JOBS
    + """
local ids = redis.call('ZRANGEBYSCORE', ready, '-inf', now, 'LIMIT', 0, ARGV[4])
for _, id in ipairs(ids) do
    local job = load(id)
    if not job or not active(job) then
        redis.call('ZREM', ready, id)
    else
        local due = math.max(job.available, job.deadline or 0)
        if due > now then
            redis.call('ZADD', ready, due, id)
        else
            if job.cancel_requested then
                return {settle(id, job, 'cancelled')}
            end
            if job.attempts >= job.max_attempts then
                return {settle(id, job, 'failed', ARGV[2], ARGV[3])}
            end
            job.status, job.token = 'queued', ARGV[1]
            job.deadline = now + job.visibility * 1000
            job.cancellable, job.cancel_requested = nil, nil
            local packed = save(id, job)
            redis.call('ZADD', ready, job.deadline, id)
            return {packed, redis.call('HGET', records, 'p:' .. id) or '', now - due}
        end
    end
end
return false
"""
)

LEASE = (
    _JOBS
    + """
local id = ARGV[1]
local job = load(id)
if not job or job.token ~= ARGV[2] or not active(job) or job.deadline <= now then
    return false
end
if ARGV[3] == '1' then
    check_index(ready)
    job.deadline = math.max(job.deadline, now + job.visibility * 1000)
    save(id, job)
    redis.call('ZADD', ready, job.deadline, id)
end
return {job.deadline - now, job.cancel_requested and 1 or 0}
"""
)

TRANSITION = (
    _JOBS
    + """
local id, token, operation, state, transition = ARGV[1], ARGV[2], ARGV[3], ARGV[4], ARGV[5]
local job = load(id)
if not job then return false end
local live = job.token == token and job.deadline > now
if job.transition == transition then
    if operation ~= 'start' then return job.status end
    if live and job.status == 'running' then return job.attempts end
    return false
end
if not live or job.status ~= state then return false end
job.transition = transition
if operation == 'start' then
    job.status, job.cancellable = 'running', ARGV[6] == '1'
    job.attempts = job.attempts + 1
    save(id, job)
    return job.attempts
end
if job.cancel_requested then
    settle(id, job, 'cancelled')
elseif operation == 'retry' then
    check_index(ready)
    local due = now + tonumber(ARGV[6]) * 1000
    redis.call('ZADD', ready, 'LT', due, id)
    release(job)
    job.status, job.available = 'queued', due
    save(id, job)
    redis.call('ZADD', ready, due, id)
elseif ARGV[7] ~= '' then
    settle(id, job, 'failed', ARGV[7], ARGV[8])
else
    if ARGV[6] ~= '1' then error('A successful durable job requires a result') end
    settle(id, job, 'succeeded', nil, nil, ARGV[9])
end
return job.status
"""
)

CANCEL = (
    _JOBS
    + """
local id = ARGV[1]
local job = load(id)
if not job then return false end
if job.status == 'cancelled' then return 'cancelled' end
if not active(job) then return 'already_finished' end
if job.status == 'queued' or job.deadline <= now then
    settle(id, job, 'cancelled')
    return 'cancelled'
end
if not job.cancellable then return 'unsupported' end
if not job.cancel_requested then
    job.cancel_requested = true
    save(id, job)
end
return 'requested'
"""
)

OUTCOME = """
local packed = redis.call('HGET', KEYS[1], 'j:' .. ARGV[1])
if not packed then return false end
local result_key = 'r:' .. ARGV[1]
if redis.call('HSTRLEN', KEYS[1], result_key) <= tonumber(ARGV[2]) then
    local result = redis.call('HGET', KEYS[1], result_key)
    if result then return {packed, result} end
end
return {packed}
"""

PRUNE = (
    _JOBS
    + """
local before = now - tonumber(ARGV[1]) * 1000
local ids = redis.call('ZRANGEBYSCORE', finished, '-inf', before, 'LIMIT', 0, ARGV[2])
local deleted = 0
for _, id in ipairs(ids) do
    local job = load(id)
    if job and not active(job) and job.finished <= before then
        if job.key and redis.call('HGET', records, job.key) == id then
            redis.call('HDEL', records, 'j:' .. id, 'p:' .. id, 'r:' .. id, job.key)
        else
            redis.call('HDEL', records, 'j:' .. id, 'p:' .. id, 'r:' .. id)
        end
        deleted = deleted + 1
    end
    if not job or active(job) or job.finished <= before then
        redis.call('ZREM', finished, id)
    else
        redis.call('ZADD', finished, job.finished, id)
    end
end
return deleted
"""
)
