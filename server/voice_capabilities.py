"""Trusted voice capabilities. Model output selects an operation, never its permissions."""
from dataclasses import dataclass
from enum import Enum, auto


class Effect(Enum):
    REPLY = auto()
    READ = auto()
    PROPOSAL = auto()
    CHANGE = auto()
    COMMIT = auto()


class Handler(Enum):
    REPLY = auto()
    PHONE = auto()
    SEARCH = auto()
    ANALYZE = auto()
    CANCEL = auto()
    PROPOSE = auto()


@dataclass(frozen=True)
class Capability:
    name: str
    handler: Handler
    effect: Effect
    description: str = ''
    routing: str = ''
    receipt_seconds: int = 0
    compact_routing: str = ''

    @property
    def lookup(self):
        return self.effect is Effect.READ and self.handler in (Handler.SEARCH, Handler.PHONE, Handler.ANALYZE)

    @property
    def read_only(self):
        return self.effect in (Effect.READ, Effect.REPLY)


class Catalog:
    def __init__(self, operations):
        self._operations = {}
        for op in operations:
            if op.name in self._operations:
                raise ValueError('Duplicate voice operation')
            self._operations[op.name] = op

    def get(self, name):
        return self._operations.get(name) if isinstance(name, str) else None

    def resolve(self, verdict):
        # Resolve only a validated verdict. Never let an attached live_tool
        # override the policy of a native action.
        kind = verdict.get('intent')
        tool = verdict.get('live_tool')
        if tool is not None:
            op = self.get(tool)
            if kind != 'none' or not op or op.handler in (Handler.PHONE, Handler.REPLY):
                return None
            return op
        op = self.get(kind)
        return op if op and op.handler in (Handler.PHONE, Handler.REPLY) else None

    def reusable_lookup(self, verdict):
        op = self.resolve(verdict)
        return bool(op and op.lookup)

    def lookup_prompt(self):
        return '\n\n'.join(op.compact_routing for op in self._operations.values() if op.lookup and op.compact_routing)

    def descriptions(self):
        return ', '.join(op.description for op in self._operations.values() if op.description)

    def prompt(self):
        return '\n\n'.join(op.routing for op in self._operations.values() if op.routing)
