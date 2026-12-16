"""A strict YAML loader for ``config.yaml`` and referenced YAML credential files (rule R6).

It is PyYAML's safe loader with three refusals added: a duplicate key in a mapping (a later key
would silently override an earlier safety setting), an alias (anchors can expand a small file into
a huge document), and nesting deeper than :data:`MAX_DEPTH`.
"""

from __future__ import annotations

from typing import Any, Final

import yaml
from yaml.nodes import MappingNode, Node, SequenceNode

MAX_DEPTH: Final = 32


class StrictYamlError(ValueError):
    """The text is valid YAML but breaks one of the strict loader's rules."""


class _Loader(yaml.SafeLoader):
    def compose_node(self, parent: Node | None, index: int) -> Node | None:
        if self.check_event(yaml.AliasEvent):
            raise StrictYamlError("YAML aliases are not allowed")
        return super().compose_node(parent, index)

    def construct_mapping(self, node: MappingNode, deep: bool = False) -> dict[Any, Any]:
        keys: set[object] = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=deep)
            if key in keys:
                raise StrictYamlError(
                    f"duplicate key {key!r} at line {key_node.start_mark.line + 1}"
                )
            keys.add(key)
        return super().construct_mapping(node, deep=deep)


def _depth(node: Node, limit: int) -> None:
    stack: list[tuple[Node, int]] = [(node, 1)]
    while stack:
        current, depth = stack.pop()
        if depth > limit:
            raise StrictYamlError(f"YAML nested deeper than {limit} levels")
        if isinstance(current, SequenceNode):
            stack.extend((child, depth + 1) for child in current.value)
        elif isinstance(current, MappingNode):
            for key, value in current.value:
                stack.append((key, depth + 1))
                stack.append((value, depth + 1))


def load(text: str) -> object:
    """Parse one YAML document. Raises :class:`yaml.YAMLError` or :class:`StrictYamlError`."""
    loader = _Loader(text)
    try:
        try:
            node = loader.get_single_node()
        except RecursionError:
            raise StrictYamlError(f"YAML nested deeper than {MAX_DEPTH} levels") from None
        if node is None:
            return None
        _depth(node, MAX_DEPTH)
        return loader.construct_document(node)
    finally:
        loader.dispose()
