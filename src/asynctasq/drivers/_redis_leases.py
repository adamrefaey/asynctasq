"""Atomic Redis list claims, settlement and visibility-timeout recovery."""

from uuid import uuid4

DEFAULT_VISIBILITY_TIMEOUT = 3600
ENTRY_PREFIX = b"\x00asynctasq:redis:v1\x00"
_HEADER_SIZE = len(ENTRY_PREFIX) + 26


class RedisReceipt(bytes):
    """Keep the lease token with its delivery for as long as the caller needs it."""

    queue: str
    token: bytes

    def __new__(cls, body: bytes, queue: str, token: bytes) -> "RedisReceipt":
        receipt = super().__new__(cls, body)
        receipt.queue = queue
        receipt.token = token
        return receipt


def encode_entry(task_data: bytes, delay_seconds: int, visibility_timeout: int) -> bytes:
    """Keep default ready entries in their existing wire format."""
    if not 0 <= visibility_timeout <= 9_999_999_999:
        raise ValueError("Redis visibility_timeout is outside the supported range")
    if (
        not delay_seconds
        and visibility_timeout == DEFAULT_VISIBILITY_TIMEOUT
        and not task_data.startswith(ENTRY_PREFIX)
    ):
        return task_data
    # Unique members allow identical delayed payloads to coexist in a sorted set.
    return b"".join(
        (ENTRY_PREFIX, uuid4().bytes, f"{visibility_timeout:010d}".encode("ascii"), task_data)
    )


def entry_body(entry: bytes) -> bytes:
    if (
        len(entry) >= _HEADER_SIZE
        and entry.startswith(ENTRY_PREFIX)
        and entry[_HEADER_SIZE - 10 : _HEADER_SIZE].isdigit()
    ):
        return entry[_HEADER_SIZE:]
    return entry


_SERVER_TIME = """
local function now()
    local clock = redis.call('TIME')
    return tonumber(clock[1]) + tonumber(clock[2]) / 1000000
end
"""

SCHEDULE = (
    _SERVER_TIME
    + """
return redis.call('ZADD', KEYS[1], now() + tonumber(ARGV[1]), ARGV[2])
"""
)

_MAINTAIN = """
local function maintain(queue, leased, leases, delayed, limit, deadline)
    local due = redis.call('ZRANGEBYSCORE', delayed, '-inf', deadline, 'LIMIT', 0, limit)
    if #due > 0 then
        redis.call('LPUSH', queue, unpack(due))
        redis.call('ZREM', delayed, unpack(due))
    end
    local expired = redis.call('ZRANGEBYSCORE', leases, '-inf', deadline, 'LIMIT', 0, limit)
    for _, id in ipairs(expired) do
        local entry = redis.call('HGET', leased, id)
        if entry then
            redis.call('LPUSH', queue, entry)
            redis.call('HDEL', leased, id)
        end
        redis.call('ZREM', leases, id)
    end
    return math.max(#due, #expired)
end
"""

CLAIM = (
    _SERVER_TIME
    + _MAINTAIN
    + """
local claimed_at
if KEYS[4] then
    claimed_at = now()
    maintain(KEYS[1], KEYS[2], KEYS[3], KEYS[4], ARGV[4], claimed_at)
end
local entry = redis.call('LINDEX', KEYS[1], -1)
if not entry then
    return false
end
local ttl = tonumber(ARGV[2])
local body = entry
local header = #ARGV[3] + 26
if #entry >= header and string.sub(entry, 1, #ARGV[3]) == ARGV[3] then
    local encoded_ttl = string.sub(entry, header - 9, header)
    if string.match(encoded_ttl, '^%d+$') then
        ttl = tonumber(encoded_ttl)
        body = string.sub(entry, header + 1)
    end
end
redis.call('HSET', KEYS[2], ARGV[1], entry)
redis.call('ZADD', KEYS[3], (claimed_at or now()) + ttl, ARGV[1])
redis.call('LTRIM', KEYS[1], 0, -2)
return body
"""
)

MAINTAIN = (
    _SERVER_TIME + _MAINTAIN + "return maintain(KEYS[1], KEYS[2], KEYS[3], KEYS[4], ARGV[1], now())"
)

REQUEUE = """
local entry = redis.call('HGET', KEYS[1], ARGV[1])
if not entry then
    return 0
end
redis.call('LPUSH', KEYS[3], entry)
redis.call('HDEL', KEYS[1], ARGV[1])
return redis.call('ZREM', KEYS[2], ARGV[1])
"""

FINISH = """
if redis.call('HEXISTS', KEYS[1], ARGV[1]) == 0 then
    return 0
end
if KEYS[4] then
    redis.call('LPUSH', KEYS[4], ARGV[2])
end
redis.call('HDEL', KEYS[1], ARGV[1])
redis.call('ZREM', KEYS[2], ARGV[1])
if KEYS[3] then
    redis.call('INCR', KEYS[3])
end
return 1
"""
