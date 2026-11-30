"""Value Precision core: the fields being edited (and the field basket), value maths, drawing helpers and middle-mouse sliding."""

import blf
import bpy
import copy
import gpu
import math
import re
import struct
import time
from bpy.types import Operator
from decimal import Decimal
from gpu_extras.batch import batch_for_shader
from typing import NamedTuple, Optional

try:
    from . import socket_limits  # declared ranges of built-in node inputs (generated, see tools/)
except ImportError:  # not running as part of the package
    socket_limits = None


# --------------------------------------------------------------------------- constants

# Splits a data path such as  modifiers["GeometryNodes"]["Socket_2"]  into the pointer part
# (everything before the last subscript) and the custom-property name. Geometry Nodes group
# inputs and user-defined properties are exposed this way rather than as RNA attributes.
_CUSTOM = re.compile(r'^(?P<ptr>.*?)\.?\["(?P<name>(?:[^"\\]|\\.)*)"\]$')

# Event types that type a digit (top row and numpad).
_DIGITS = {name: str(i) for i, name in enumerate(
    ('ZERO', 'ONE', 'TWO', 'THREE', 'FOUR', 'FIVE', 'SIX', 'SEVEN', 'EIGHT', 'NINE'))}
_DIGITS.update({f'NUMPAD_{i}': str(i) for i in range(10)})

# Keys with a fixed meaning inside the popup; they cannot be assigned to configurable actions.
_RESERVED_KEYS = frozenset(_DIGITS) | {'MINUS', 'NUMPAD_MINUS', 'BACK_SPACE', 'SPACE', 'RET',
                                       'NUMPAD_ENTER', 'ESC'}
# Extra, always-on shift inputs in addition to the two configurable keys.
_FINER_EXTRA = frozenset({'UP_ARROW', 'WHEELUPMOUSE'})
_COARSER_EXTRA = frozenset({'DOWN_ARROW', 'WHEELDOWNMOUSE'})

_MAX_SHIFT = 9      # highest power of ten (used by sliding, which has no bar)
_TYPE_MAX_SHIFT = 5  # highest exponent on the typing popup's bar; the bar shows 6 of them at a time
# Below zero the exponent continues (÷10^-1 is x10, x10^-1 is ÷10) down to -_TYPE_MAX_SHIFT for decimal
# fields. The bar normally shows 0..5 and only slides left, to -1..4, -2..3 ..., once the exponent goes negative.
_MAX_DIGITS = 12    # cap on typed digits
_DRIFT_TOLERANCE = 1e-4  # a value this close (relatively) to its displayed form counts as that form
_DIV, _MUL = 'DIV', 'MUL'
_FINE_EXTRA = 1    # decimals finer the slide step gets while Shift is held
# Speed-sensitive sliding: below _ACCEL_SLOW pixels per second a drag is one to one; the faster the
# mouse moves, the more steps each pixel is worth, up to _ACCEL_MAX times at _ACCEL_FAST and above.
_ACCEL_SLOW, _ACCEL_FAST, _ACCEL_MAX = 500.0, 3000.0, 2
_PIXELS_PER_STEP = 10.0  # UI pixels of horizontal drag per step, before the sensitivity multiplier
_ACCEL_SMOOTHING = 0.04  # seconds over which the measured mouse speed is averaged
# Package name when installed as a folder, module name when installed as a single .py file
# (``__package__`` is empty then, and Blender would not find the preferences).
_basket = []        # _Ref entries: the hand-picked fields that are edited together (see "field basket")


def key_name(identifier: str) -> str:
    """Human-readable name for an event type identifier ('ONE' -> '1')."""
    item = bpy.types.Event.bl_rna.properties['type'].enum_items.get(identifier)
    return item.name if item else identifier


class _Shared:
    """State shared by the typing popup and the slide (module globals cannot be shared across files)."""
    sliding = False   # True while a slide is in progress (prevents a second one starting)
    handoff = None    # field and step passed from the typing popup to the slide it starts


shared = _Shared()


# Package name the preferences are stored under.
_ADDON_ID = __package__ or __name__


def _prefs(context):
    """The addon's preferences, or None when it is not registered as an addon."""
    try:
        return context.preferences.addons[_ADDON_ID].preferences
    except KeyError:
        return None


# --------------------------------------------------------------------------- value helpers

def _float32(value: float) -> float:
    """The nearest 32-bit float, which is how Blender stores most numbers."""
    return struct.unpack('<f', struct.pack('<f', value))[0]


def count_decimals(value: float) -> int:
    """Number of decimals the value was meant to have (0.05 -> 2, 33.6 -> 1, 90.0000025 -> 0).

    Blender stores most numbers as 32-bit floats, which keep only about seven significant
    digits: 33.6 is stored as 33.599998474..., so counting digits directly would find six
    decimals. Instead this looks for the fewest decimals that give back the very same stored
    number. Values that round to zero at six decimals count as 0, like a whole number.
    """
    value = abs(float(value))
    if not math.isfinite(value) or round(value, 6) == 0:
        return 0
    try:
        stored = _float32(value)
        for decimals in range(7):
            if _float32(round(value, decimals)) == stored:
                return decimals
    except OverflowError:  # larger than a 32-bit float can hold: fall back to plain digits
        pass
    return len(f'{value:.6f}'.rstrip('0').partition('.')[2])


def round_to_display(value: float, precision: Optional[int]) -> float:
    """``value`` as the field displays it, but only when the difference is just drift.

    1.19999 on a field showing 3 decimals is displayed as 1.2, and the 0.00001 is float drift,
    so it counts as 1.2. A small value is a real value, not drift: 0.0005 would round to 0.001
    and 0.0004 to 0, so those are left alone. Drift is judged relative to the value
    (``_DRIFT_TOLERANCE``), and a value that would round to zero is never snapped.
    """
    if precision is None or not math.isfinite(value):
        return value
    shown = round(value, precision)
    if shown != 0 and abs(value - shown) <= _DRIFT_TOLERANCE * abs(shown):
        return shown
    return value


def initial_shift(display_value: float, is_int: bool, limit: int = _MAX_SHIFT,
                  precision: Optional[int] = None) -> int:
    """Auto-detected starting exponent (for ÷) of a field currently showing ``display_value``.

    It is the number of decimals the value has (0.05 -> 2), so typing 3 gives 0.03. Fields
    without decimals (0, 1, 10 ...) start at 0. Integer fields always use 0 (they start in
    multiply mode, see ``invoke``).

    ``precision`` is the number of decimals the field displays. A stored value can differ from
    what is shown by more than float32 noise (1.19999 is displayed as 1.2), so the value is
    rounded to the displayed precision first: what you see is what gets detected.
    """
    if is_int:
        return 0
    return min(limit, count_decimals(round_to_display(display_value, precision)))


def _scaled(negative: bool, digits: str, shift: int, mode: str) -> Decimal:
    """Typed digits scaled by 10**shift, as an exact Decimal (no float rounding noise)."""
    exponent = shift if mode == _MUL else -shift
    return Decimal(f"{'-' if negative else ''}{digits}e{exponent}")


def shifted_value(negative: bool, digits: str, shift: int, mode: str = _DIV) -> Optional[float]:
    """Typed digits ÷ or × 10**shift as a float, or None when nothing was typed.

    Going through Decimal means 5 with ÷10^3 is exactly 0.005, not 0.005000000000000001.
    """
    if not digits:
        return None
    return float(_scaled(negative, digits, shift, mode))


def preview_text(negative: bool, digits: str, shift: int, mode: str) -> str:
    """Exact plain-notation result for display ('0.005', '500000'), or an em dash if empty."""
    if not digits:
        return '—'
    return format(_scaled(negative, digits, shift, mode), 'f')


def shift_decimal(value: float, places: int, flip: bool = False) -> float:
    """``value`` with its decimal point moved ``places`` to the right (negative: to the left).

    ``flip`` negates the result. It works on the cleaned decimal, so float noise is dropped:
    33.599998474 (how a 32-bit float stores 33.6) moved two places left is exactly 0.336.
    """
    clean = Decimal(f'{value:.{count_decimals(value)}f}')
    result = clean.scaleb(places)
    return float(-result if flip else result) + 0.0  # + 0.0 turns -0.0 into 0.0


class Target:
    """One numeric field: a scalar or a single vector component.

    Handles regular RNA properties and ID custom properties (Geometry Nodes inputs), ints and
    floats. Raises ``ValueError`` for anything else so the caller can simply pass the key press
    through. Fields that are edited together (the axes of a vector) are grouped by ``TargetSet``.
    """

    def __init__(self, context, prop_tuple):
        # context.property is (owner, data_path, index); validate it before trusting it.
        if not isinstance(prop_tuple, tuple) or len(prop_tuple) != 3:
            raise ValueError('Not a numeric field')
        owner, path, index = prop_tuple
        if not isinstance(owner, bpy.types.bpy_struct) or not isinstance(path, str) or not path:
            raise ValueError('Not a numeric field')

        # Split the path into "struct that owns the value" + "property name".
        match = _CUSTOM.match(path)
        if match:
            ptr_path, self.name, self.custom = match['ptr'], bpy.utils.unescape_identifier(match['name']), True
        else:
            ptr_path, _, self.name = path.rpartition('.')
            self.custom = False
            if '[' in self.name:
                raise ValueError('Unsupported property path')
        self.pointer = owner.path_resolve(ptr_path) if ptr_path else owner
        if not isinstance(self.pointer, bpy.types.bpy_struct):
            raise ValueError('Not a numeric field')
        self.rotation = False  # True when the field is shown in degrees but stored in radians
        self.precision = None  # decimals the field displays (RNA float properties only)

        if self.custom:
            value = self.pointer[self.name]
            self.array = hasattr(value, 'typecode')  # IDPropertyArray exposes a typecode
            sample = value[max(0, index)] if self.array else value
            if isinstance(sample, bool) or not isinstance(sample, (int, float)):
                raise ValueError('Not a numeric field')
            self.is_int = isinstance(sample, int)
            prop = None
        else:
            prop = self.pointer.bl_rna.properties.get(self.name)
            if prop is None or prop.type not in {'FLOAT', 'INT'}:
                raise ValueError('Not a numeric field')
            if prop.is_readonly:
                raise ValueError('The field is read-only')
            self.array = prop.is_array
            self.is_int = prop.type == 'INT'
            if prop.type == 'FLOAT':
                self.precision = prop.precision
            self.rotation = (prop.type == 'FLOAT' and prop.unit == 'ROTATION'
                             and context.scene.unit_settings.system_rotation == 'DEGREES')
        if self.array and index < 0:
            raise ValueError('Hover a single component')  # whole-vector widgets (colour swatches ...)
        self.index = max(0, index)
        # "All axes" only makes sense for a flat vector (not a matrix) with several components.
        self.multi = False
        if self.array:
            try:
                # Blender pads array_dimensions to three entries: (3, 0, 0) for a vector,
                # (4, 4, 0) for a matrix. Only the non-zero entries are real dimensions.
                dims = getattr(prop, 'array_dimensions', None)
                flat = self.custom or dims is None or sum(1 for d in dims if d) <= 1
                self.multi = bool(flat and self.count() > 1)
            except (AttributeError, TypeError, ReferenceError):
                pass
        self.label = self._label(prop)
        self.soft = self._soft_limits(prop)

    def component(self, index: int) -> 'Target':
        """The same property viewed as its ``index``-th component (a copy of this field)."""
        member = copy.copy(self)
        member.index = index
        member.multi = False
        return member

    def _label(self, prop) -> str:
        """A name worth showing: the socket / input name rather than 'default_value'.

        * Geometry Nodes modifier inputs are stored as 'Socket_2'; look the real name up in the
          node group's interface.
        * Node sockets expose their value as 'default_value'; use the socket's own name, with
          the node's label for context.
        * Anything else uses the property's UI name.
        """
        pointer = self.pointer
        try:
            if self.custom:
                if isinstance(pointer, bpy.types.NodesModifier) and pointer.node_group:
                    for item in pointer.node_group.interface.items_tree:
                        if item.item_type == 'SOCKET' and item.identifier == self.name:
                            return item.name
                return self.name
            name = prop.name
            owner_name = getattr(pointer, 'name', None)
            if (self.name == 'default_value' or not name) and isinstance(owner_name, str) and owner_name:
                node = getattr(pointer, 'node', None)
                node_name = (node.label or node.name) if node is not None else ''
                return f'{node_name}: {owner_name}' if node_name else owner_name
            return name or self.name.replace('_', ' ').title()
        except (AttributeError, ReferenceError, RuntimeError):
            return self.name.replace('_', ' ').title()

    def _socket_limits(self):
        """Range of a node socket's value as (low, high), or None when it is not known.

        Blender keeps the range of a socket internally and does not expose it to Python, so it
        comes from three places:

        * a group node (a custom node): the limits set on the group's interface socket, which
          Python can read;
        * an interface socket being edited in the sidebar: its own min / max;
        * a built-in node: the table generated from Blender itself (socket_limits.py). An input
          of a node that the table knows about, but that is not listed, has no limit.

        Anything else falls back to the range of the socket's type.
        """
        socket = self.pointer
        if hasattr(socket, 'min_value') and hasattr(socket, 'max_value'):
            return socket.min_value, socket.max_value  # an interface item's default value
        node = getattr(socket, 'node', None)
        if node is None:
            return None
        tree = getattr(node, 'node_tree', None)
        if tree is not None:  # group node
            for item in tree.interface.items_tree:
                if (item.item_type == 'SOCKET' and item.identifier == socket.identifier
                        and getattr(item, 'in_out', 'INPUT') in {'INPUT', 'BOTH'}):
                    return getattr(item, 'min_value', None), getattr(item, 'max_value', None)
            return None
        if socket_limits is not None and node.bl_idname in socket_limits.SCANNED:
            return socket_limits.LIMITS.get(node.bl_idname, {}).get(socket.identifier, (None, None))
        return None  # a node newer than the table: unknown

    def _soft_limits(self, prop) -> tuple:
        """(low, high) the native sliders stop at, in stored units; None means no limit.

        Sources: the UI settings of a custom property (Geometry Nodes inputs); the range of a
        node socket (see _socket_limits); otherwise the property's own soft range.
        """
        huge = 1e9  # Blender's "no limit" is +-FLT_MAX (floats) or INT_MIN / INT_MAX (ints)
        low = high = None
        try:
            if self.custom:
                ui = self.pointer.id_properties_ui(self.name).as_dict()
                low, high = ui.get('soft_min', ui.get('min')), ui.get('soft_max', ui.get('max'))
            else:
                low, high = prop.soft_min, prop.soft_max
                socket_type = getattr(bpy.types, 'NodeSocket', None)
                is_socket = socket_type is not None and isinstance(self.pointer, socket_type)
                if self.name == 'default_value' and (is_socket or hasattr(self.pointer, 'min_value')):
                    declared = self._socket_limits()
                    if declared is not None:
                        low, high = declared
                    elif (low, high) in {(-10000.0, 10000.0), (-10000, 10000)}:
                        low = high = None  # the generic range every plain socket reports, not a real limit
            low = None if low is None or abs(low) >= huge else low
            high = None if high is None or abs(high) >= huge else high
        except (AttributeError, KeyError, TypeError, ValueError, ReferenceError, RuntimeError):
            return (None, None)
        return (low, high)

    @staticmethod
    def _temporary_limit(start: float) -> float:
        """Temporary limit for a slide that starts beyond a soft limit (``start`` is its distance from zero).

        It is the next multiple of the value's own magnitude (the largest power of ten not above it):
        125 -> 200, 200 -> 300, 350 -> 400, 1250 -> 2000, 0.37 -> 0.5. When that would leave less than
        a quarter of the value as room (190 -> 200), it moves up one more multiple, so there is always
        useful room to slide.
        """
        step = 10.0 ** math.floor(math.log10(start))
        limit = (math.floor(start / step + 1e-9) + 1) * step
        while limit < start * 1.25:
            limit += step
        return limit

    def soft_clamp(self, raw_value: float, start_raw: float) -> float:
        """Keep a slid value inside the soft limits.

        A side whose limit the start value (``start_raw``, the value when the slide began) is
        already beyond gets a temporary limit instead (see ``_temporary_limit``): 125 with a soft
        maximum of 100 can slide up to 200. Only that side changes; the other limit stays as it
        is. The next slide starts from the new value, so a value that is back inside the range is
        limited by the real soft limits again.
        """
        low, high = self.soft
        # A little slack so float32 storage (0.1 is stored as 0.10000000149...) never counts as "outside".
        slack = lambda limit: max(1e-6, abs(limit) * 1e-5)
        if low is not None:
            if start_raw < low - slack(low):
                low = -self._temporary_limit(abs(start_raw))
            raw_value = max(raw_value, low)
        if high is not None:
            if start_raw > high + slack(high):
                high = self._temporary_limit(abs(start_raw))
            raw_value = min(raw_value, high)
        return raw_value

    def raw(self) -> float:
        """Stored value (radians for rotations)."""
        value = self.pointer[self.name] if self.custom else getattr(self.pointer, self.name)
        return value[self.index] if self.array else value

    def display(self) -> float:
        """Value as the user sees it (degrees for rotations); used for auto-detection."""
        value = self.raw()
        return math.degrees(value) if self.rotation else value

    def write(self, display_value: float, start_raw=None) -> None:
        """Store a value given in display units (degrees for rotations).

        With ``start_raw`` the value is kept inside the soft limits first (sliding only).
        """
        value = math.radians(display_value) if self.rotation else display_value
        if start_raw is not None:
            value = self.soft_clamp(value, start_raw)
        if self.is_int:
            value = int(round(value))
        if self.array:
            values = self.pointer[self.name] if self.custom else getattr(self.pointer, self.name)
            values[self.index] = value
        elif self.custom:
            self.pointer[self.name] = value
        else:
            setattr(self.pointer, self.name, value)
        owner = self.pointer.id_data
        if owner is not None:
            owner.update_tag()  # make sure the owning ID is flagged for undo and depsgraph

    def count(self) -> int:
        """Number of components: 1 for a scalar, 3 for a location, 4 for a colour ..."""
        if not self.array:
            return 1
        return len(self.pointer[self.name] if self.custom else getattr(self.pointer, self.name))

    def to_display(self, raw_value: float) -> float:
        """Stored value -> value as shown (radians -> degrees for rotations)."""
        return math.degrees(raw_value) if self.rotation else raw_value

    def to_raw(self, display_value: float) -> float:
        """Value as shown -> stored value (degrees -> radians for rotations)."""
        return math.radians(display_value) if self.rotation else display_value

    def write_raw(self, raw_value: float) -> None:
        """Store an exact stored value (no unit conversion); used to restore or re-apply."""
        if self.array:
            values = self.pointer[self.name] if self.custom else getattr(self.pointer, self.name)
            values[self.index] = raw_value
        elif self.custom:
            self.pointer[self.name] = raw_value
        else:
            setattr(self.pointer, self.name, raw_value)
        owner = self.pointer.id_data
        if owner is not None:
            owner.update_tag()

    def autokey(self, context, index=None) -> None:
        """Mirror native behaviour: with Auto Keying on, only update channels already animated.

        Driven channels are skipped. Any failure is ignored on purpose: the value is already
        written and auto-keying is a convenience.
        """
        try:
            owner = self.pointer.id_data
            animation = getattr(owner, 'animation_data', None)
            if (not context.scene.tool_settings.use_keyframe_insert_auto
                    or animation is None or animation.action is None):
                return
            path = self.pointer.path_from_id('["' + bpy.utils.escape_identifier(self.name) + '"]'
                                             if self.custom else self.name)
            if index is None:
                index = self.index
            if not self.array:
                index = -1  # a scalar has a single channel
            animated = any(f.data_path == path and (index < 0 or f.array_index == index)
                           for f in animation.action.fcurves)
            if animated and not any(d.data_path == path for d in animation.drivers):
                owner.keyframe_insert(path, index=index)
        except (AttributeError, RuntimeError, TypeError, ValueError, ReferenceError):
            pass


class TargetSet:
    """The fields edited together: the hovered one (the lead) and the others that go with it.

    For a vector the members are its components. Everything the popup and the slide do to
    "every axis" goes through here, one member at a time, so each member keeps its own unit
    conversion, soft limits and int rounding. Calls without a member act on the lead.
    """

    def __init__(self, members, lead: int = 0, basket: bool = False):
        self.members = list(members)
        self.index = lead     # position of the lead in ``members``
        self.basket = basket  # True when the members are the hand-picked field basket

    @classmethod
    def from_hover(cls, context, prop_tuple) -> 'TargetSet':
        """Resolve the hovered field; a vector component brings its sibling components along."""
        target = Target(context, prop_tuple)
        if target.multi:
            return cls([target.component(i) for i in range(target.count())], target.index)
        return cls([target])

    @classmethod
    def for_hover(cls, context, prop_tuple) -> 'TargetSet':
        """Like ``from_hover``, but when the hovered field is in the basket, edit the whole basket."""
        target = Target(context, prop_tuple)  # raises for anything that is not an editable number
        if _basket:  # nothing to look up (and no cost) while the basket is empty
            try:
                ref = _make_ref(*prop_tuple)
            except _TARGET_ERRORS:
                ref = None
            if ref is not None and ref in _basket:
                members = basket_targets(context)  # also drops entries that no longer exist
                if len(members) > 1 and ref in _basket:
                    return cls(members, _basket.index(ref), basket=True)
        if target.multi:
            return cls([target.component(i) for i in range(target.count())], target.index)
        return cls([target])

    @property
    def toggle_hint(self) -> str:
        """What the all-members key does, for the hint line."""
        return 'whole basket' if self.basket else 'all axes'

    @property
    def toggle_label(self) -> str:
        """Text of the all-members switch in the popup and the slide panel."""
        return f'Basket: {len(self.members)}' if self.basket else 'All Axes'

    @property
    def lead(self) -> Target:
        return self.members[self.index]

    @property
    def multi(self) -> bool:
        """True when there is more than the hovered field (the "All" toggle is available)."""
        return len(self.members) > 1

    @property
    def is_int(self) -> bool:
        return self.lead.is_int

    @property
    def label(self) -> str:
        return self.lead.label

    @property
    def precision(self) -> Optional[int]:
        """Decimals the lead field displays (None when unknown)."""
        return self.lead.precision

    # ---- the lead field ----------------------------------------------------------
    def raw(self) -> float:
        return self.lead.raw()

    def display(self) -> float:
        return self.lead.display()

    def write(self, display_value: float, start_raw=None) -> None:
        self.lead.write(display_value, start_raw)

    def write_raw(self, raw_value: float) -> None:
        self.lead.write_raw(raw_value)

    def to_display(self, raw_value: float) -> float:
        return self.lead.to_display(raw_value)

    def to_raw(self, display_value: float) -> float:
        return self.lead.to_raw(display_value)

    def soft_clamp(self, raw_value: float, start_raw: float) -> float:
        return self.lead.soft_clamp(raw_value, start_raw)

    # ---- every member ------------------------------------------------------------
    def count(self) -> int:
        return len(self.members)

    def raw_values(self) -> list:
        """Stored value of every member."""
        return [m.raw() for m in self.members]

    def display_values(self) -> list:
        """Every member as the user sees it."""
        return [m.display() for m in self.members]

    def write_raw_values(self, values) -> None:
        """Store exact stored values, one per member (ints are rounded)."""
        for member, value in zip(self.members, values):
            member.write_raw(int(round(value)) if member.is_int else value)

    def write_display_values(self, values) -> None:
        """Store one value per member, each given in that member's display units."""
        self.write_raw_values([m.to_raw(v) for m, v in zip(self.members, values)])

    def write_all(self, display_value: float) -> None:
        """Store the same typed value in every member."""
        for member in self.members:
            member.write(display_value)

    def follow(self, delta: float, originals) -> None:
        """Move every member but the lead by ``delta`` from where it started (``originals``, stored).

        Each member stops at its own soft limits. The lead keeps the value it has now.
        """
        values = []
        for i, (member, original) in enumerate(zip(self.members, originals)):
            if i == self.index:
                values.append(member.raw())
            else:
                moved = member.to_raw(member.to_display(original) + delta)
                values.append(member.soft_clamp(moved, original))
        self.write_raw_values(values)

    def autokey(self, context, member: int = None) -> None:
        """Auto-key the lead, or the ``member``-th member."""
        (self.lead if member is None else self.members[member]).autokey(context)

# --------------------------------------------------------------------------- field basket

_TARGET_ERRORS = (ValueError, KeyError, AttributeError, TypeError, ReferenceError, RuntimeError)
# Data-blocks that own a node tree of their own (the tree is not listed in bpy.data.node_groups).
_NODE_TREE_OWNERS = ('materials', 'worlds', 'scenes', 'lights', 'textures', 'linestyles')


class _NotKeepable(ValueError):
    """The hovered field exists but cannot be remembered (not inside a saved data-block, or linked)."""


class _Ref(NamedTuple):
    """A field in the basket, as a stable address rather than a live pointer.

    Python pointers into Blender data go stale after undo or when a node is deleted, so the basket
    keeps where to find the field (data-block collection and name, path inside it, vector index)
    and looks it up again every time it is used.
    """
    collection: str   # bpy.data collection holding the data-block, e.g. 'objects'
    name: str         # name of the data-block
    sub: str          # '' or 'node_tree' for the node tree embedded in a material, world ...
    path: str         # data path from the data-block to the property
    index: int        # vector component (-1 for a scalar)


def _locate_id(id_data):
    """Where to find ``id_data`` again: (collection, name, sub), or None for something unaddressable."""
    if id_data is None or getattr(id_data, 'library', None) is not None:
        return None  # not a data-block, or linked from another file (read-only)
    for prop in bpy.data.bl_rna.properties:
        if prop.type != 'COLLECTION':
            continue
        collection = getattr(bpy.data, prop.identifier, None)
        if collection is not None and collection.get(id_data.name) == id_data:
            return prop.identifier, id_data.name, ''
    if getattr(id_data, 'is_embedded_data', False):
        for identifier in _NODE_TREE_OWNERS:
            for owner in getattr(bpy.data, identifier):
                if getattr(owner, 'node_tree', None) == id_data:
                    return identifier, owner.name, 'node_tree'
    return None


def _make_ref(owner, path: str, index: int) -> _Ref:
    """Address of the hovered field (``context.property``); raises ValueError when it cannot be kept."""
    id_data = owner.id_data
    located = _locate_id(id_data)
    if located is None:
        raise _NotKeepable('This field cannot be added to the basket')
    base = '' if owner == id_data else owner.path_from_id()  # '' when the owner is the data-block itself
    full = base + ('' if not base or path.startswith('[') else '.') + path
    return _Ref(*located, full, index)


def _resolve_ref(context, ref: _Ref) -> Optional[Target]:
    """The field a basket entry points to, or None when it is gone or no longer editable."""
    try:
        collection = getattr(bpy.data, ref.collection, None)
        id_data = collection.get(ref.name) if collection is not None else None
        if id_data is not None and ref.sub:
            id_data = getattr(id_data, ref.sub, None)
        if id_data is None:
            return None
        return Target(context, (id_data, ref.path, ref.index))
    except _TARGET_ERRORS:
        return None


def basket_targets(context) -> list:
    """Every field in the basket that still exists, as ``Target`` objects (dead entries are dropped)."""
    alive = [(ref, _resolve_ref(context, ref)) for ref in _basket]
    _basket[:] = [ref for ref, target in alive if target is not None]
    return [target for _ref, target in alive if target is not None]


def _describe(target: Target) -> str:
    """Short name for a message: 'Location X', 'Scale Z', or just the label for a scalar."""
    if not target.array:
        return target.label
    try:
        subtype = target.pointer.bl_rna.properties[target.name].subtype
    except (AttributeError, KeyError):
        subtype = ''
    if subtype in {'XYZ', 'TRANSLATION', 'EULER', 'DIRECTION', 'VELOCITY', 'ACCELERATION', 'XYZ_LENGTH', 'COORDINATES'} \
            and target.index < 4:
        return f'{target.label} {"XYZW"[target.index]}'
    if subtype in {'COLOR', 'COLOR_GAMMA'} and target.index < 4:
        return f'{target.label} {"RGBA"[target.index]}'
    if target.name == 'default_value' and subtype not in {'COLOR', 'COLOR_GAMMA'} and target.index < 3:
        return f'{target.label} {"XYZ"[target.index]}'  # a vector socket on a node
    return f'{target.label} [{target.index + 1}]'


@bpy.app.handlers.persistent
def _on_file_load(*_args):
    _basket.clear()  # the names in the basket belong to the previous file

_shader = None  # cached builtin shader; released by release_shader()


def release_shader() -> None:
    """Drop the cached GPU shader wrapper (called from unregister)."""
    global _shader
    _shader = None


# --------------------------------------------------------------------------- drawing

def _rgba(value) -> tuple:
    """Theme colours may be RGB or RGBA; always return RGBA."""
    color = tuple(float(c) for c in value)
    return color if len(color) == 4 else (*color[:3], 1.0)


def _mix(first: tuple, second: tuple, amount: float) -> tuple:
    """Linear blend from ``first`` to ``second`` (0 = first, 1 = second)."""
    return tuple(p + (q - p) * amount for p, q in zip(first, second))


def _path(left, bottom, width, height, radius) -> list:
    """Vertices of a (rounded) rectangle, ordered for a triangle fan."""
    radius = min(max(0.0, radius), width * .5, height * .5)
    if radius < .5:
        return [(left, bottom), (left + width, bottom), (left + width, bottom + height), (left, bottom + height)]
    steps = max(5, min(12, math.ceil(radius)))  # corner segments; enough for UI sizes
    points = []
    # Four corners: (centre x, centre y, start angle), counter-clockwise from bottom-left.
    for cx, cy, start in ((left + radius, bottom + radius, math.pi),
                          (left + width - radius, bottom + radius, math.pi * 1.5),
                          (left + width - radius, bottom + height - radius, 0.0),
                          (left + radius, bottom + height - radius, math.pi * .5)):
        for i in range(steps + 1):
            angle = start + math.pi * .5 * i / steps
            points.append((cx + math.cos(angle) * radius, cy + math.sin(angle) * radius))
    return points


def _fill(left, bottom, width, height, color, radius=0.0) -> None:
    """Draw a filled, optionally rounded rectangle in region pixel coordinates."""
    global _shader
    if width <= 0 or height <= 0 or color[3] <= 0:
        return
    if _shader is None:
        _shader = gpu.shader.from_builtin('UNIFORM_COLOR')
    _shader.bind()
    _shader.uniform_float('color', color)
    batch_for_shader(_shader, 'TRI_FAN', {'pos': _path(left, bottom, width, height, radius)}).draw(_shader)


def _text(text, size, rect, color, align='LEFT', pad=0.0) -> None:
    """Draw ``text`` vertically centred in ``rect``; align is 'LEFT' or 'CENTER'."""
    left, bottom, width, height = rect
    blf.size(0, size)
    text_w = blf.dimensions(0, text)[0]
    x = left + pad if align == 'LEFT' else left + (width - text_w) * .5
    # Centre on a fixed reference height so digits and letters sit on the same baseline.
    blf.position(0, x, bottom + (height - blf.dimensions(0, 'Ag')[1]) * .5, 0)
    blf.color(0, *color)
    blf.draw(0, text)

# --------------------------------------------------------------------------- sliding

def step_size(shift: int, mode: str) -> Decimal:
    """Size of one slide step: 10^-shift in divide mode, 10^shift in multiply mode (exact)."""
    return Decimal(1).scaleb(shift if mode == _MUL else -shift)


def slide_value(original: float, step: Decimal, ticks: int) -> Optional[float]:
    """Value after dragging ``ticks`` whole steps away from ``original``, on the step grid.

    * ``ticks == 0`` returns None: the value is left exactly as it was.
    * If ``original`` already sits on the grid, the result is original + ticks * step.
    * If it does not (0.0537 with step 0.001), the first tick in each direction lands on the
      nearest grid value in that direction (0.054 up, 0.053 down) and the rest follow.

    Whole-grid indices times an exact Decimal step avoid float noise like 0.30000000000000004.
    """
    if ticks == 0:
        return None
    ratio = original / float(step)
    nearest = round(ratio)
    tolerance = max(1e-3, abs(ratio) * 1e-6)  # float32 storage is slightly off-grid
    if abs(ratio - nearest) <= tolerance:
        index = nearest + ticks
    elif ticks > 0:
        index = math.ceil(ratio) + ticks - 1
    else:
        index = math.floor(ratio) + ticks + 1
    return float(Decimal(index) * step)


def accel_gain(speed: float) -> float:
    """Multiplier for mouse movement at ``speed`` UI pixels per second (1 = one to one).

    Flat below _ACCEL_SLOW, then rising smoothly (quadratically, so moderate speeds stay
    controllable) to _ACCEL_MAX at _ACCEL_FAST and above.
    """
    t = max(0.0, min(1.0, (speed - _ACCEL_SLOW) / (_ACCEL_FAST - _ACCEL_SLOW)))
    return 1.0 + (_ACCEL_MAX - 1.0) * t * t


def _region_at(window, point):
    """The (area, region) under window coordinates ``point``.

    Keymap handlers run in the window's context, not the hovered region's, so the region is
    looked up by position. Narrow regions (header, sidebar) are checked before the main one.
    """
    for area in window.screen.areas:
        for region in sorted(area.regions, key=lambda r: r.type == 'WINDOW'):
            if region.type not in {'WINDOW', 'UI', 'HEADER', 'TOOL_HEADER'} or region.width < 2:
                continue
            if (region.x <= point[0] < region.x + region.width
                    and region.y <= point[1] < region.y + region.height):
                return area, region
    return None, None


def _draw_slide(state: dict) -> None:
    """POST_PIXEL draw callback for the slide HUD (field name, live value, current step)."""
    context = bpy.context
    region = context.region
    if region is None or region.as_pointer() != state['region']:
        return
    prefs = context.preferences
    ui = prefs.themes[0].user_interface
    menu, item = ui.wcol_menu_back, ui.wcol_menu_item
    scale = max(.25, float(prefs.system.ui_scale))
    base = float(prefs.ui_styles[0].widget.points) * scale
    big, small = base * 1.5, base * .85
    text_c, text_sel = _rgba(item.text), _rgba(item.text_sel)
    selected, inner = _rgba(item.inner_sel), _rgba(menu.inner)

    operator = '×' if state['mode'] == _MUL else '÷'
    step_text = format(step_size(state['eff_shift'], state['mode']), 'f')
    title = state['label']
    main = state['value_text']
    step_line = f"step   {operator} 10^{state['eff_shift']}   =   {step_text}"
    hint = (f"{state['coarser_name']} / {state['finer_name']}: step   {state['mode_name']}: ÷ ×   "
            + (f"{state['all_name']}: {state['all_hint']}   " if state['multi'] else '')
            + "Shift: finer   RMB: cancel")

    pad = 10 * scale
    blf.size(0, base)
    all_w = blf.dimensions(0, state['all_label'])[0] + pad * 1.4  # the same note as in the typing popup
    widths = [blf.dimensions(0, title)[0] + ((pad * .5 + all_w) if state['multi'] else 0),
              blf.dimensions(0, step_line)[0]]
    blf.size(0, big)
    widths.append(blf.dimensions(0, main)[0])
    blf.size(0, small)
    widths.append(blf.dimensions(0, hint)[0])
    width = max(widths) + pad * 2
    heights = (small * 1.7, base * 1.7, big * 1.7, base * 1.6)  # bottom -> top
    height = sum(heights) + pad
    if state['top_left'] is not None:
        # Continuing from the typing popup: its title and value rows have the same heights as
        # these, so keeping the top-left corner leaves them exactly where they were.
        left, bottom = state['top_left'][0], state['top_left'][1] - height
    else:
        left, bottom = state['mouse'][0] + 12 * scale, state['mouse'][1] + 12 * scale
    left = min(max(left, 2), max(2, region.width - width - 2))
    bottom = min(max(bottom, 2), max(2, region.height - height - 2))
    radius = base * 1.6 * min(1.0, max(0.0, float(menu.roundness))) * .5

    gpu.state.blend_set('ALPHA')
    _fill(left, bottom, width, height, _rgba(menu.outline), radius)
    inset = max(1.0, scale)
    _fill(left + inset, bottom + inset, width - inset * 2, height - inset * 2, inner, max(0.0, radius - inset))
    y = bottom + pad * .5
    _text(hint, small, (left, y, width, heights[0]), _mix(text_c, inner, .35), pad=pad)
    y += heights[0]
    _text(step_line, base, (left, y, width, heights[1]), text_c, pad=pad)
    y += heights[1]
    _fill(left + inset * 2, y, width - inset * 4, heights[2], selected, radius * .8)
    _text(main, big, (left, y, width, heights[2]), text_sel, pad=pad)
    y += heights[2]
    _text(title, base, (left, y, width, heights[3]), text_c, pad=pad)
    if state['multi']:
        # Same note as in the typing popup: top right, lit while all axes move together.
        rect = (left + width - pad - all_w, y + base * .15, all_w, heights[3] - base * .3)
        on = state['all_axes']
        _fill(*rect, selected if on else _mix(inner, _rgba(menu.outline), .35), radius * .6)
        _text(state['all_label'], base, rect, text_sel if on else text_c, 'CENTER')
    gpu.state.blend_set('NONE')


_SLIDE_ERRORS = (ReferenceError, AttributeError, TypeError, ValueError, RuntimeError, KeyError)


class VP_OT_slide(Operator):
    """Middle-mouse sliding: write live while dragging, restore on cancel, commit on release."""

    bl_idname = 'value_precision.slide'
    bl_label = 'Value Precision Slide'
    bl_description = 'Hold middle mouse over a number field and drag to change it in clean steps'
    bl_options = {'UNDO', 'INTERNAL'}  # one undo step, pushed only when the slide is committed

    def invoke(self, context, event):
        window = context.window
        handoff, shared.handoff = shared.handoff, None  # always consumed, so a stale one never leaks into a later press
        if shared.sliding or window is None:
            return {'PASS_THROUGH'}
        prefs = _prefs(context)

        if handoff is not None:
            # Started from the typing popup: the field, region and step are already known.
            self._target = handoff['target']
            area, region = handoff['area'], handoff['region']
            start_x, start_y = handoff['mouse']
            try:
                display = self._target.display()
                original_raw = self._target.raw()
                original_all = self._target.raw_values()
            except _SLIDE_ERRORS:
                return {'PASS_THROUGH'}
        else:
            # Direct: plain middle mouse over a field, unless sliding is popup-only.
            if event.type != 'MIDDLEMOUSE' or event.value != 'PRESS':
                return {'PASS_THROUGH'}
            if prefs is not None and prefs.slide_trigger != 'DIRECT':
                return {'PASS_THROUGH'}
            start_x, start_y = event.mouse_x, event.mouse_y
            area, region = _region_at(window, (start_x, start_y))
            if area is None:
                return {'PASS_THROUGH'}
            try:
                # The hovered button is only visible from inside its own region.
                with context.temp_override(window=window, area=area, region=region):
                    if getattr(bpy.context, 'region_popup', None) is not None:
                        return {'PASS_THROUGH'}
                    self._target = TargetSet.for_hover(bpy.context, getattr(bpy.context, 'property', None))
                    display = self._target.display()
                    original_raw = self._target.raw()
                    original_all = self._target.raw_values()
            except _SLIDE_ERRORS:
                return {'PASS_THROUGH'}  # not a numeric field: native middle-mouse (panning) continues

        coarser = prefs.coarser_key if prefs else 'Z'
        finer = prefs.finer_key if prefs else 'X'
        mode_key = prefs.mode_key if prefs else 'C'
        self._coarser = frozenset({coarser}) | _COARSER_EXTRA
        self._finer = frozenset({finer}) | _FINER_EXTRA
        self._mode_key = mode_key
        all_key = prefs.all_key if prefs else 'A'
        self._all_key = all_key
        self._pixels = _PIXELS_PER_STEP * max(.25, float(context.preferences.system.ui_scale))
        self._sensitivity = max(0.1, prefs.slide_sensitivity) if prefs else 5.0
        self._accelerate = True  # faster drags are worth more steps per pixel (Shift always drags one to one)
        self._ui_scale = max(.25, float(context.preferences.system.ui_scale))
        self._speed = 0.0                   # smoothed mouse speed, in UI pixels per second
        self._last_time = time.perf_counter()

        if handoff is not None:
            # Carry over what the popup showed: exponent, divide / multiply and all-axes.
            mode, shift = handoff['mode'], min(handoff['shift'], _MAX_SHIFT)
            all_axes = bool(handoff['all_axes']) and self._target.multi
            # The same whole-number rule as a direct slide: a field without decimals never starts
            # coarser than 0.1, even though the popup shows 0 decimals for it. An exponent chosen in
            # the popup (or a field with decimals) is kept; Z still goes coarser during the slide.
            if (mode == _DIV and not self._target.is_int and shift == 0
                    and not count_decimals(round_to_display(display, self._target.precision))):
                shift = 1
        else:
            # Same starting-step logic as typing, except for a field without decimals (0, 1, 10 ...):
            # typing starts it at 0 decimals, but a slide starts at 0.1, because whole steps are too
            # coarse for a drag. Holding Shift then gives 0.01. A field that already has decimals
            # slides in steps of its last decimal, as before.
            all_axes = self._target.basket  # a basket is meant to be edited together; A narrows it to one
            if self._target.is_int:
                mode, shift = _MUL, 0
            else:
                mode, shift = _DIV, max(1, initial_shift(display, False, precision=self._target.precision))

        self._original_all = original_all           # every axis as it was (restored on cancel)
        self._expected_all = list(original_all)     # what we last wrote (for the re-apply timer)
        self._base = display                # value the current drag distance is measured from
        self._base_raw = original_raw       # the same value in stored units (exact)
        self._original_display = display            # hovered axis as it was, in display units
        self._window = window
        self._frozen = False                # True while the cursor is hidden and held
        self._center = (start_x, start_y)   # where the cursor is held while it is frozen
        self._virtual_x = float(start_x)    # horizontal position as if the cursor could move freely
        self._anchor_x = self._virtual_x    # where the current measurement starts
        self._ticks = 0
        self._state = {
            'region': region.as_pointer(),
            'mouse': (start_x - region.x, start_y - region.y),
            # Started from the popup: keep its top-left corner so the panel does not jump.
            'top_left': ((handoff['card'][0], handoff['card'][1] + handoff['card'][3])
                         if handoff is not None and handoff.get('card') else None),
            'label': self._target.label,
            'shift': shift,                 # step exponent chosen by detection / keys
            'eff_shift': shift,             # exponent actually used (adds the Shift-held bonus)
            'fine': False,                  # True while Shift is held
            'mode': mode,
            'is_int': self._target.is_int,
            'value_text': '',
            'coarser_name': key_name(coarser),
            'finer_name': key_name(finer),
            'mode_name': key_name(mode_key),
            'multi': self._target.multi,    # hovered field is one axis of a vector, or in the basket
            'all_label': self._target.toggle_label,
            'all_hint': self._target.toggle_hint,
            'all_axes': all_axes,           # move every axis together
            'all_name': key_name(all_key),
        }
        self._refresh_text()
        self._space = type(area.spaces.active)
        self._region_type = region.type
        self._handle = self._space.draw_handler_add(_draw_slide, (self._state,), self._region_type, 'POST_PIXEL')
        # Timer: re-apply our value while sliding, as animation evaluation can overwrite it.
        self._timer = context.window_manager.event_timer_add(.1, window=window)
        shared.sliding = True
        context.window_manager.modal_handler_add(self)
        window.cursor_modal_set('NONE')  # hidden and held in place, like a native number field
        self._frozen = True
        region.tag_redraw()
        return {'RUNNING_MODAL'}

    # ---- helpers -----------------------------------------------------------------

    def _refresh_text(self) -> None:
        """Format the live value for the HUD (never fewer decimals than the step shows)."""
        state = self._state
        try:
            value = self._target.display()
            step_decimals = max(0, state['eff_shift'] if state['mode'] == _DIV else -state['eff_shift'])
            decimals = max(step_decimals, count_decimals(value))
            state['value_text'] = f'{value:.{decimals}f}'
        except _SLIDE_ERRORS:
            pass

    def _cleanup(self, context) -> None:
        """Remove the handler and timer and refresh the screen. Safe to call twice."""
        shared.sliding = False
        handle = getattr(self, '_handle', None)
        if handle is not None:
            self._space.draw_handler_remove(handle, self._region_type)
            self._handle = None
        timer = getattr(self, '_timer', None)
        if timer is not None:
            context.window_manager.event_timer_remove(timer)
            self._timer = None
        if getattr(self, '_frozen', False):
            self._frozen = False
            try:
                self._window.cursor_warp(*self._center)  # the cursor reappears where the slide began
                self._window.cursor_modal_restore()
            except (RuntimeError, ReferenceError, AttributeError):
                pass
        for area in context.screen.areas if context.screen else ():
            area.tag_redraw()

    def _restore(self) -> None:
        """Put the original value back (cancel path); failures are ignored on purpose."""
        try:
            self._target.write_raw_values(self._original_all)
        except _SLIDE_ERRORS:
            pass

    def cancel(self, context):
        """Called by Blender if the modal is aborted from outside (file load, window closed)."""
        self._restore()
        self._cleanup(context)

    def _update_effective(self) -> None:
        """Exponent in use: the chosen one, plus the Shift bonus (a smaller step) while held.

        The bonus is temporary and never stored, so it cannot accumulate between slides.
        """
        state = self._state
        extra = _FINE_EXTRA if state['fine'] and not state['is_int'] else 0
        # Finer means a smaller step: a bigger exponent when dividing, a smaller one when multiplying.
        shift = state['shift'] + extra if state['mode'] == _DIV else state['shift'] - extra
        state['eff_shift'] = max(0 if state['is_int'] else -_MAX_SHIFT, min(_MAX_SHIFT, shift))

    def _reanchor(self, context, event) -> None:
        """Continue the drag from the current value, so a step change never makes it jump."""
        self._base = self._target.display()
        self._base_raw = self._target.raw()
        self._expected_all = self._target.raw_values()
        self._anchor_x = self._virtual_x
        self._ticks = 0
        self._refresh_text()
        self._redraw(context)

    def _set_step(self, context, event, *, shift=None, mode=None) -> None:
        """Change the step mid-drag; the drag continues from the current value at the new step."""
        state = self._state
        if mode is not None:
            state['mode'] = mode
        if shift is not None:
            state['shift'] = shift
        self._update_effective()
        self._reanchor(context, event)

    def _follow(self) -> None:
        """Make every other axis follow the hovered axis' total change since the drag began.

        Each other axis = its original value + (hovered now - hovered originally). Axes that
        started apart stay apart by the same amount; axes that started equal stay equal. Using
        the total change, not the change since A was pressed, means pressing A after sliding
        one axis brings the others along at once.
        """
        target = self._target
        target.follow(target.display() - self._original_display, self._original_all)

    def _write_drag(self, value) -> bool:
        """Write one drag result: ``value`` is the hovered axis in display units, None = back at the anchor.

        Returns True when a soft limit stopped the hovered axis.
        """
        target = self._target
        clamped = False
        if value is None:
            target.write_raw(self._base_raw)    # back at the anchor: exactly as it was
        else:
            start = self._original_all[target.index]
            raw = target.to_raw(value)
            clamped = target.soft_clamp(raw, start) != raw  # stopped at a soft limit
            target.write(value, start_raw=start)
        if self._state['all_axes'] and target.multi:
            self._follow()
        return clamped

    def _track_mouse(self, event) -> None:
        """Update the virtual horizontal position from a mouse move.

        The cursor is frozen: every move is measured from the point where the slide began and the
        cursor is put back there, so the drag can go on forever. Putting it back causes one more
        move event at that point, which adds nothing.
        """
        center_x, center_y = self._center
        moved_x, moved_y = event.mouse_x - center_x, event.mouse_y - center_y
        if moved_x or moved_y:
            self._virtual_x += moved_x * self._gain(moved_x, event)
            self._window.cursor_warp(center_x, center_y)

    def _gain(self, moved_x: int, event) -> float:
        """How many pixels of drag this mouse move is worth, from how fast the mouse is going.

        The speed is averaged over a few hundredths of a second so one jumpy event does not
        matter, and it falls back at once when the mouse stops. Holding Shift (the precise
        mode) always drags one to one.
        """
        if not self._accelerate:
            return 1.0
        now = time.perf_counter()
        elapsed = max(now - self._last_time, 1e-3)
        self._last_time = now
        speed = abs(moved_x) / elapsed / self._ui_scale
        self._speed += (speed - self._speed) * (1.0 - math.exp(-elapsed / _ACCEL_SMOOTHING))
        return 1.0 if event.shift else accel_gain(self._speed)

    def _apply_drag(self, context, event) -> None:
        """Write the value for the current horizontal distance (whole steps only)."""
        ticks = math.trunc((self._virtual_x - self._anchor_x) / self._pixels * self._sensitivity)  # sensitivity multiplier (preference), tuned to match Blender's feel
        if ticks == self._ticks:
            return
        self._ticks = ticks
        step = step_size(self._state['eff_shift'], self._state['mode'])
        value = slide_value(self._base, step, ticks)
        clamped = self._write_drag(value)
        self._expected_all = self._target.raw_values()  # read back: includes clamping / float32
        self._refresh_text()
        self._redraw(context)
        if clamped:
            # Stopped at a soft limit: measure from here, so reversing moves the value straight away.
            self._reanchor(context, event)

    @staticmethod
    def _redraw(context) -> None:
        """The HUD may live in a different area than the one under the cursor; refresh all."""
        for area in context.screen.areas if context.screen else ():
            area.tag_redraw()

    # ---- event handling ----------------------------------------------------------

    def modal(self, context, event):
        state = self._state
        kind = event.type
        try:
            if kind == 'WINDOW_DEACTIVATE' or (kind in {'ESC', 'RIGHTMOUSE'} and event.value == 'PRESS'):
                self._restore()
                self._cleanup(context)
                return {'CANCELLED'}

            if kind == 'MIDDLEMOUSE' and event.value == 'RELEASE':
                now = self._target.raw_values()
                changed = now != self._original_all
                if changed:
                    # Keyframe each changed axis once, like a native edit.
                    for axis, (before, after) in enumerate(zip(self._original_all, now)):
                        if before != after:
                            self._target.autokey(context, axis)
                self._cleanup(context)
                return {'FINISHED'} if changed else {'CANCELLED'}

            # Holding Shift makes the step one decimal finer; every event carries the key state,
            # so pressing or releasing it mid-drag is picked up immediately.
            if event.shift != state['fine']:
                state['fine'] = event.shift
                self._update_effective()
                self._reanchor(context, event)

            if kind in {'MOUSEMOVE', 'INBETWEEN_MOUSEMOVE'}:
                self._track_mouse(event)
                self._apply_drag(context, event)
            elif kind == 'TIMER':
                if self._target.raw_values() != self._expected_all:
                    self._target.write_raw_values(self._expected_all)
            elif event.value == 'PRESS':
                if kind in self._coarser:
                    self._set_step(context, event, shift=max(0 if state['is_int'] else -_MAX_SHIFT, state['shift'] - 1))
                elif kind in self._finer:
                    self._set_step(context, event, shift=min(_MAX_SHIFT, state['shift'] + 1))
                elif kind == self._mode_key and not state['is_int']:
                    self._set_step(context, event, mode=_DIV if state['mode'] == _MUL else _MUL)
                elif kind == self._all_key and state['multi']:
                    # Toggle moving all axes. Switching on brings the other axes along right away;
                    # switching off leaves them where they are.
                    state['all_axes'] = not state['all_axes']
                    if state['all_axes']:
                        self._follow()
                    self._reanchor(context, event)
        except _SLIDE_ERRORS:
            self.report({'WARNING'}, 'The field changed during the slide; the original value was restored')
            self._restore()
            self._cleanup(context)
            return {'CANCELLED'}
        return {'RUNNING_MODAL'}
