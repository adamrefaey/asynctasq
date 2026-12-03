"""Track an individual backend delivery without using message contents as its ID."""


class _RepeatedBody(bytes):
    """Give deliveries distinct objects when a client reuses a bytes instance."""


class DeliveryReceipts[T]:
    def __init__(self) -> None:
        self._entries: dict[int, tuple[str, bytes, T]] = {}

    def add(self, queue: str, body: bytes, handle: T) -> bytes:
        if id(body) in self._entries:
            body = _RepeatedBody(body)
        # Keep the body alive so Python cannot reuse its identity before settlement.
        self._entries[id(body)] = (queue, body, handle)
        return body

    def get(self, queue: str, body: bytes) -> T | None:
        entry = self._entries.get(id(body))
        return entry[2] if entry is not None and entry[0] == queue else None

    def discard(self, queue: str, body: bytes) -> bool:
        key = id(body)
        entry = self._entries.get(key)
        if entry is not None and entry[0] == queue:
            del self._entries[key]
            return True
        return False

    def clear(self) -> None:
        self._entries.clear()

    def __len__(self) -> int:
        return len(self._entries)
