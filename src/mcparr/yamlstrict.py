"""A strict YAML loader for ``config.yaml`` and referenced YAML credential files (rule R6).

It is PyYAML's safe loader with these refusals added: a duplicate key in a mapping (a later key
would silently override an earlier safety setting), a key that is not a plain value, an alias
(anchors can expand a small file into a huge document), and nesting deeper than
:data:`MAX_DEPTH`. Every failure is a :class:`yaml.YAMLError` or a :class:`StrictYamlError`.
"""

from __future__ import annotations

from typing import Any, Final

import yaml
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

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
            if not isinstance(key_node, ScalarNode):
                raise StrictYamlError(
                    f"mapping keys must be plain values (line {key_node.start_mark.line + 1})"
                )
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
    """Parse one YAML document. Raises :class:`yaml.YAMLError` or :class:`StrictYamlError`, and
    nothing else, whatever the text: PyYAML's scanner and constructors raise other exceptions on
    some input (a bad ``!!bool``, an out-of-range escape, a huge integer)."""
    loader = _Loader(text)
    try:
        node = loader.get_single_node()
        if node is None:
            return None
        _depth(node, MAX_DEPTH)
        return loader.construct_document(node)
    except (StrictYamlError, yaml.YAMLError):
        raise
    except RecursionError:
        raise StrictYamlError(f"YAML nested deeper than {MAX_DEPTH} levels") from None
    except Exception as error:  # noqa: BLE001 - every other parser failure is a refusal
        raise StrictYamlError(f"YAML cannot be read: {type(error).__name__}") from None
    finally:
        loader.dispose()
