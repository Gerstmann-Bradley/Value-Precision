bl_info = {
    "name": "Value Precision",
    "author": "Bradley Animation",
    "version": (1, 0, 0),
    "blender": (4, 2, 0),
    "location": "Hover a number field: press ` to type, hold middle mouse to slide",
    "description": "Type digits for exact decimals, slide values in clean steps.",
    "category": "Interface",
}

import blf
import bpy
import gpu
from bpy.props import BoolProperty, EnumProperty, FloatProperty, StringProperty
from bpy.types import AddonPreferences, Operator

from .value_precision import (
    Target,
    TargetSet,
    VP_OT_slide,
    _ADDON_ID,
    _COARSER_EXTRA,
    _DIGITS,
    _DIV,
    _FINER_EXTRA,
    _MAX_DIGITS,
    _MUL,
    _NotKeepable,
    _RESERVED_KEYS,
    _TARGET_ERRORS,
    _TYPE_MAX_SHIFT,
    _basket,
    _describe,
    _fill,
    _make_ref,
    _mix,
    _on_file_load,
    _prefs,
    _rgba,
    _text,
    basket_targets,
    initial_shift,
    key_name,
    preview_text,
    release_shader,
    shared,
    shift_decimal,
    shifted_value,
)


# --------------------------------------------------------------------------- preferences

class VP_Preferences(AddonPreferences):
    """Add-on preferences: the sliding trigger, the drag distance and the configurable keys."""

    bl_idname = _ADDON_ID

    adjust_existing: BoolProperty(
        name='Adjust Existing Value',
        description='With nothing typed, changing the sign, exponent or divide / multiply in the popup edits the '
                    "field's current value: the sign flips it, and a new exponent moves its decimal point "
                    '(33.6 with the exponent raised from 1 to 3 becomes 0.336). When off, those controls only '
                    'affect the digits you type next, and confirming with nothing typed leaves the field untouched',
        default=True)
    # Stored as event-type identifiers so they survive restarts; set through VP_OT_capture_key.
    coarser_key: StringProperty(name='Coarser Key', description='Decrease the exponent (fewer decimals); it can go below zero', default='Z')
    finer_key: StringProperty(name='Finer Key', description='Increase the exponent (more decimals)', default='X')
    mode_key: StringProperty(name='Mode Key', description='Switch between divide and multiply', default='C')
    sign_key: StringProperty(name='Sign Key', description='Switch between positive and negative', default='V')
    all_key: StringProperty(
        name='All Axes Key',
        description='Toggle applying the change to every axis of a vector, or to the whole field basket, while typing or sliding',
        default='A')
    slide_trigger: EnumProperty(
        name='Slide Trigger',
        description='How a slide is started. Pressing the middle mouse button inside the typing popup '
                    'always starts one, whichever you choose',
        items=(('DIRECT', 'Middle Mouse over a Field',
                'Hold the middle mouse button over a number field and drag'),
               ('POPUP', 'From Popup Only',
                'Open the typing popup first, then press the middle mouse button inside it. '
                'Plain middle mouse over a field always pans')),
        default='DIRECT')
    slide_sensitivity: FloatProperty(
        name='Slide Sensitivity',
        description='How many steps a drag is worth: higher values change the value faster for the same '
                    'mouse movement, lower values give finer control',
        default=5.0, min=0.1, soft_max=20.0)

    def draw(self, context):
        layout = self.layout
        layout.prop(self, 'adjust_existing')

        slide = layout.box()
        slide.label(text='Sliding (hold middle mouse over a field and drag)')
        slide.prop(self, 'slide_trigger')
        slide.label(text='Inside the typing popup, the middle mouse button switches to sliding with the chosen step.')
        slide.prop(self, 'slide_sensitivity')
        slide.label(text='Middle mouse is bound in the "View2D", "View2D Buttons List" and "Window" keymaps.')

        box = layout.box()
        box.label(text='Keys inside the popup and while sliding (click, then press a key)')
        for attr, label in (('coarser_key', 'Coarser (smaller exponent)'),
                            ('finer_key', 'Finer (bigger exponent)'),
                            ('mode_key', 'Switch ÷ / ×'),
                            ('sign_key', 'Switch + / −'),
                            ('all_key', 'All axes (vectors)')):
            row = box.row(align=True)
            row.label(text=label)
            op = row.operator(VP_OT_capture_key.bl_idname, text=key_name(getattr(self, attr)))
            op.target = attr
        box.label(text='Mouse wheel and Up / Down arrows also change the exponent; the bar and switch work with the mouse.')

        layout.label(text='Typing: digits, Minus, Backspace.  Confirm: Space, Enter, trigger key again, or a click outside the popup.')
        layout.label(text='Cancel: Esc or right click.')
        try:
            # Show the trigger key binding with Blender's own keymap widget.
            import rna_keymap_ui
            keyconfig = context.window_manager.keyconfigs.user
            keymap = keyconfig.keymaps.get('User Interface')
            item = next(k for k in keymap.keymap_items if k.idname == VP_OT_entry.bl_idname)
            rna_keymap_ui.draw_kmi([], keyconfig, keymap, item, layout, 0)
            if item.active and item.type == 'MIDDLEMOUSE':
                # The popup uses the middle mouse button to switch to sliding, so it cannot open with it.
                warning = layout.box()
                warning.alert = True
                warning.label(text='The popup key is the middle mouse button, which switches the popup to '
                                   'sliding. Please choose another key.', icon='ERROR')
        except (AttributeError, StopIteration, ImportError):
            pass  # keymap not available (e.g. background mode); the rest of the panel still works

        basket = layout.box()
        basket.label(text='Field basket: hand-pick fields (hover, press the key) to edit them together')
        try:
            import rna_keymap_ui
            keyconfig = context.window_manager.keyconfigs.user
            keymap = keyconfig.keymaps.get('User Interface')
            for idname in (VP_OT_basket_toggle.bl_idname, VP_OT_basket_clear.bl_idname):
                item = next(k for k in keymap.keymap_items if k.idname == idname)
                rna_keymap_ui.draw_kmi([], keyconfig, keymap, item, basket, 0)
        except (AttributeError, StopIteration, ImportError):
            pass

class VP_OT_capture_key(Operator):
    """Preferences helper: wait for the next key press and store it for one popup action."""

    bl_idname = 'value_precision.capture_key'
    bl_label = 'Set Key'
    bl_description = 'Click, then press the key to use'
    bl_options = {'INTERNAL'}

    target: StringProperty(options={'HIDDEN'})  # name of the preference to set

    def invoke(self, context, _event):
        context.window_manager.modal_handler_add(self)
        context.workspace.status_text_set('Press a key (Esc to cancel)')
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        # Let the window keep redrawing and tracking the mouse while we wait.
        if event.type in {'MOUSEMOVE', 'INBETWEEN_MOUSEMOVE', 'TIMER', 'TIMER_REPORT'}:
            return {'PASS_THROUGH'}
        if event.value != 'PRESS':
            return {'RUNNING_MODAL'}
        context.workspace.status_text_set(None)
        if event.type == 'ESC':
            return {'CANCELLED'}
        if event.type in {'LEFTMOUSE', 'RIGHTMOUSE', 'MIDDLEMOUSE'} or event.type.startswith(('WHEEL', 'EVT_TWEAK')):
            return {'CANCELLED'}  # mouse buttons are not valid keys here
        if event.type in _RESERVED_KEYS:
            self.report({'WARNING'}, f'{key_name(event.type)} is used for typing or confirming')
            return {'CANCELLED'}
        prefs = _prefs(context)
        if prefs is not None:
            others = ({prefs.coarser_key, prefs.finer_key, prefs.mode_key, prefs.sign_key, prefs.all_key}
                      - {getattr(prefs, self.target)})
            if event.type in others:
                self.report({'WARNING'}, f'{key_name(event.type)} is already used by another action')
                return {'CANCELLED'}
            setattr(prefs, self.target, event.type)
        context.area.tag_redraw()
        return {'FINISHED'}

class VP_OT_basket_toggle(Operator):
    """Add the hovered field to the basket of fields that are edited together, or take it out."""

    bl_idname = 'value_precision.basket_toggle'
    bl_label = 'Toggle Field in Basket'
    bl_description = 'Add the hovered number field to the basket, or remove it if it is already there'
    bl_options = {'INTERNAL'}

    def invoke(self, context, _event):
        prop_tuple = getattr(context, 'property', None)
        if prop_tuple is None:
            return {'PASS_THROUGH'}
        try:
            target = Target(context, prop_tuple)  # validates that it is a numeric, editable field
            ref = _make_ref(*prop_tuple)
        except _NotKeepable as error:
            self.report({'WARNING'}, str(error))
            return {'CANCELLED'}
        except _TARGET_ERRORS:
            return {'PASS_THROUGH'}  # not a field the add-on handles: the key keeps its normal meaning
        basket_targets(context)  # drop entries that no longer exist
        name = _describe(target)
        if ref in _basket:
            _basket.remove(ref)
            self.report({'INFO'}, f'Basket: removed {name} ({len(_basket)} left)')
        else:
            _basket.append(ref)
            self.report({'INFO'}, f'Basket: added {name} ({len(_basket)} in basket)')
        return {'FINISHED'}


class VP_OT_basket_clear(Operator):
    """Empty the basket."""

    bl_idname = 'value_precision.basket_clear'
    bl_label = 'Clear Basket'
    bl_description = 'Remove every field from the basket'
    bl_options = {'INTERNAL'}

    def invoke(self, context, _event):
        if not _basket:
            return {'PASS_THROUGH'}
        count = len(_basket)
        _basket.clear()
        self.report({'INFO'}, f'Basket cleared ({count} field{"s" if count != 1 else ""} removed)')
        return {'FINISHED'}

def _draw(state: dict) -> None:
    """POST_PIXEL draw callback for the popup.

    ``state`` is the operator's plain dict (not the operator itself, which may be freed while
    the handler is still registered). The card, bar and mode-switch rectangles computed here are
    stored back into ``state`` so the modal handler can hit-test mouse clicks against them.
    """
    context = bpy.context
    region = context.region
    # The handler is registered for a region *type* on every space of that class; only draw
    # in the one region the popup belongs to.
    if region is None or region.as_pointer() != state['region']:
        return

    # Theme colours and sizes are read every frame so theme and scale changes apply live.
    prefs = context.preferences
    ui = prefs.themes[0].user_interface
    menu, item = ui.wcol_menu_back, ui.wcol_menu_item
    scale = max(.25, float(prefs.system.ui_scale))
    base = float(prefs.ui_styles[0].widget.points) * scale
    big, small = base * 1.5, base * .85
    text_c, text_sel = _rgba(item.text), _rgba(item.text_sel)
    selected, inner = _rgba(item.inner_sel), _rgba(menu.inner)

    # Texts.
    shift, digits, negative, mode = state['shift'], state['digits'], state['negative'], state['mode']
    entry = ('-' if negative else '') + (digits or '_')
    operator = '×' if mode == _MUL else '÷'
    main = f'{entry}   {operator} 10^{shift}   =   {preview_text(negative, digits, shift, mode)}'
    title = state['label']
    # Coarser key first, finer key second: left to right matches the direction of the bar.
    hint_keys = (f"{state['coarser_name']} / {state['finer_name']}: exponent   "
                 f"{state['mode_name']}: ÷ ×   {state['sign_name']}: + −"
                 + (f"   {state['all_name']}: {state['all_hint']}" if state['multi'] else ''))
    hint_actions = 'Space: apply   MMB: slide   RMB: cancel'
    has_mode = not state['is_int']  # integer fields are always multiply

    # Layout: measure every row first so the card fits its widest text.
    pad = 10 * scale
    gap = pad * .5
    blf.size(0, base)
    all_w = blf.dimensions(0, state['all_label'])[0] + pad * 1.4  # width of the note beside the title of vector fields
    title_w = blf.dimensions(0, title)[0] + ((gap + all_w) if state['multi'] else 0)
    blf.size(0, big)
    main_w = blf.dimensions(0, main)[0]
    blf.size(0, small)
    hint_w = max(blf.dimensions(0, hint_keys)[0], blf.dimensions(0, hint_actions)[0])
    # Controls row: [÷ ×] [+ −] [0 .. 5]; the mode switch is absent for integer fields.
    groups = ([2] if has_mode else []) + [2, _TYPE_MAX_SHIFT + 1]
    cells = sum(groups)
    controls_w = base * 1.9 * cells + gap * (len(groups) - 1)
    width = max(title_w, main_w, hint_w, controls_w) + pad * 2
    heights = (small * 1.5, small * 1.5, base * 2.0, big * 1.7, base * 1.6)  # bottom -> top
    height = sum(heights) + pad
    # Sit just above-right of the cursor, clamped inside the region.
    left = min(max(state['mouse'][0] + 12 * scale, 2), max(2, region.width - width - 2))
    bottom = min(max(state['mouse'][1] + 12 * scale, 2), max(2, region.height - height - 2))
    radius = base * 1.6 * min(1.0, max(0.0, float(menu.roundness))) * .5

    gpu.state.blend_set('ALPHA')
    # Card: outline colour underneath, background inset on top.
    _fill(left, bottom, width, height, _rgba(menu.outline), radius)
    inset = max(1.0, scale)
    _fill(left + inset, bottom + inset, width - inset * 2, height - inset * 2, inner, max(0.0, radius - inset))
    state['card'] = (left, bottom, width, height)

    # Rows are laid out from the bottom up: two hint rows, controls, main line, field name.
    dim = _mix(text_c, inner, .35)
    y = bottom + pad * .5
    _text(hint_actions, small, (left, y, width, heights[0]), dim, pad=pad)
    y += heights[0]
    _text(hint_keys, small, (left, y, width, heights[1]), dim, pad=pad)
    y += heights[1]

    row_bottom, row_height = y + base * .15, heights[2] - base * .3
    cell = (width - pad * 2 - gap * (len(groups) - 1)) / cells
    track_bg = _mix(inner, _rgba(menu.outline), .35)

    def draw_switch(x, symbols, active):
        """A two-cell switch; returns its two cell rectangles for hit-testing."""
        rects = tuple((x + cell * i, row_bottom, cell, row_height) for i in range(2))
        _fill(x, row_bottom, cell * 2, row_height, track_bg, radius * .6)
        for i, (rect, symbol) in enumerate(zip(rects, symbols)):
            if i == active:
                _fill(*rect, selected, radius * .6)
            _text(symbol, base, rect, text_sel if i == active else text_c, 'CENTER')
        return rects

    track_left = left + pad
    state['mode_rects'] = None
    if has_mode:
        state['mode_rects'] = draw_switch(track_left, ('÷', '×'), 1 if mode == _MUL else 0)
        track_left += cell * 2 + gap
    state['sign_rects'] = draw_switch(track_left, ('+', '−'), 1 if negative else 0)
    track_left += cell * 2 + gap

    bar = (track_left, row_bottom, cell * (_TYPE_MAX_SHIFT + 1), row_height)
    state['slider'] = bar
    # First exponent shown: 0 normally, the current exponent once it is negative. While the bar is
    # being scrubbed the window is held still, so the cells do not move under the mouse.
    start = state['bar_lock'] if state['bar_lock'] is not None else min(0, shift)
    state['bar_start'] = start
    _fill(*bar, track_bg, radius * .6)
    for i in range(_TYPE_MAX_SHIFT + 1):
        rect = (bar[0] + cell * i, row_bottom, cell, row_height)
        exponent = start + i
        if exponent == shift:
            _fill(*rect, selected, radius * .6)                 # current exponent
        elif exponent < shift:
            _fill(*rect, _mix(inner, selected, .35))            # tint everything below it
        _text(str(exponent), base, rect, text_sel if exponent == shift else text_c, 'CENTER')
    y += heights[2]

    _fill(left + inset * 2, y, width - inset * 4, heights[3], selected, radius * .8)
    _text(main, big, (left, y, width, heights[3]), text_sel, pad=pad)
    y += heights[3]
    _text(title, base, (left, y, width, heights[4]), text_c, pad=pad)
    state['all_rect'] = None
    if state['multi']:
        # "All Axes" note at the right end of the title row (lit when on): type once, set every axis.
        rect = (left + width - pad - all_w, y + base * .15, all_w, heights[4] - base * .3)
        state['all_rect'] = rect
        on = state['all_axes']
        _fill(*rect, selected if on else track_bg, radius * .6)
        _text(state['all_label'], base, rect, text_sel if on else text_c, 'CENTER')
    gpu.state.blend_set('NONE')

# --------------------------------------------------------------------------- operator

class VP_OT_entry(Operator):
    """The popup itself: invoke on the hovered field, collect input modally, apply once."""

    bl_idname = 'value_precision.entry'
    bl_label = 'Value Precision Entry'
    bl_description = 'Type digits that are divided or multiplied by 10^n for the hovered number field'
    bl_options = {'UNDO', 'INTERNAL'}  # UNDO: the confirmed write becomes one undo step

    def invoke(self, context, event):
        # Not over a usable field -> do nothing and let the key keep its normal meaning.
        prop_tuple = getattr(context, 'property', None)
        if prop_tuple is None or context.space_data is None or context.region is None:
            return {'PASS_THROUGH'}
        if event.type == 'MIDDLEMOUSE':
            # Inside the popup this button switches to sliding, so it cannot also open the popup.
            self.report({'WARNING'}, 'The popup key cannot be the middle mouse button. '
                                     'Change it in the add-on preferences')
            return {'PASS_THROUGH'}
        try:
            self._target = TargetSet.for_hover(context, prop_tuple)
            display = self._target.display()
        except (ValueError, KeyError, AttributeError, TypeError, ReferenceError, RuntimeError):
            return {'PASS_THROUGH'}

        prefs = _prefs(context)
        self._passthrough = True  # a confirming click is also passed on, so it can start the next field right away
        self._adjust_existing = prefs.adjust_existing if prefs else True
        self._trigger = event.type  # pressing the same key again confirms (unless it has another job)
        coarser = prefs.coarser_key if prefs else 'Z'
        finer = prefs.finer_key if prefs else 'X'
        mode_key = prefs.mode_key if prefs else 'C'
        self._finer = frozenset({finer}) | _FINER_EXTRA
        self._coarser = frozenset({coarser}) | _COARSER_EXTRA
        self._mode_key = mode_key
        sign_key = prefs.sign_key if prefs else 'V'
        self._sign_key = sign_key
        all_key = prefs.all_key if prefs else 'A'
        self._all_key = all_key
        # The result takes the sign of the current value (zero counts as positive).
        negative = display < 0

        # Starting mode and exponent. Integers start in multiply mode (dividing them is
        # pointless); floats start in divide mode with the exponent detected from the value.
        if self._target.is_int:
            mode, shift = _MUL, 0
        else:
            mode, shift = _DIV, initial_shift(display, False, _TYPE_MAX_SHIFT, self._target.precision)

        # Everything the draw callback and modal need lives in a plain dict, so the draw
        # handler never holds a reference to the operator instance.
        self._state = {
            'region': context.region.as_pointer(),
            'mouse': (event.mouse_region_x, event.mouse_region_y),
            'label': self._target.label,
            'shift': shift,
            'mode': mode,
            'is_int': self._target.is_int,
            'digits': '',
            'negative': negative,
            'initial': (negative, mode, shift),  # what the popup started as, to see what was changed
            'sign_rects': None,    # ((+ rect), (− rect)), set by _draw
            'dragging': False,     # True while the mouse is scrubbing the bar
            'slider': None,        # (left, bottom, width, height) of the bar, set by _draw
            'bar_start': 0,        # exponent of the bar's first cell, set by _draw
            'bar_lock': None,      # bar_start held fixed while the bar is scrubbed
            'mode_rects': None,    # ((÷ rect), (× rect)), set by _draw
            'card': None,          # rectangle of the whole popup
            'coarser_name': key_name(coarser),
            'finer_name': key_name(finer),
            'mode_name': key_name(mode_key),
            'sign_name': key_name(sign_key),
            'multi': self._target.multi,   # hovered field is one axis of a vector, or in the basket
            'all_axes': self._target.basket,  # apply the typed value to every axis (on from the start for a basket)
            'all_label': self._target.toggle_label,
            'all_hint': self._target.toggle_hint,
            'all_rect': None,              # rectangle of the "All" toggle, set by _draw
            'all_name': key_name(all_key),
        }
        self._space = type(context.space_data)
        self._region_type = context.region.type
        self._area, self._region = context.area, context.region  # handed to a slide started from here
        self._handle = self._space.draw_handler_add(_draw, (self._state,), self._region_type, 'POST_PIXEL')
        context.window_manager.modal_handler_add(self)
        context.region.tag_redraw()
        return {'RUNNING_MODAL'}

    # ---- helpers -----------------------------------------------------------------

    def _cleanup(self, context) -> None:
        """Remove the draw handler and refresh the screen. Safe to call more than once."""
        handle = getattr(self, '_handle', None)
        if handle is not None:
            self._space.draw_handler_remove(handle, self._region_type)
            self._handle = None
        for area in context.screen.areas if context.screen else ():
            area.tag_redraw()

    def cancel(self, context):
        """Called by Blender when the modal is aborted from outside (e.g. file load)."""
        self._cleanup(context)

    @staticmethod
    def _inside(rect, x, y) -> bool:
        return bool(rect) and rect[0] <= x < rect[0] + rect[2] and rect[1] <= y < rect[1] + rect[3]

    @staticmethod
    def _cell(state, x) -> int:
        """Exponent under region x coordinate ``x`` on the bar (the bar may start below zero)."""
        left, _bottom, width, _height = state['slider']
        index = max(0, min(_TYPE_MAX_SHIFT, int((x - left) / (width / (_TYPE_MAX_SHIFT + 1)))))
        return state['bar_start'] + index

    def _set_shift(self, context, value: int) -> None:
        """Change the exponent."""
        self._state['shift'] = value
        context.region.tag_redraw()

    def _set_mode(self, context, mode: str) -> None:
        """Switch between divide and multiply (not available for integer fields)."""
        if self._state['is_int']:
            return
        self._state['mode'] = mode
        context.region.tag_redraw()

    def _to_slide(self, context, event):
        """Middle mouse inside the popup: confirm it, then continue as a slide.

        Like any other way of confirming, this applies what was typed, or else a change of the
        sign or decimals. The slide starts from the field's new value with the exponent,
        divide / multiply and all-axes settings shown in the popup. If nothing was typed or
        changed the field is left untouched. The applied value is its own undo step, and
        cancelling the slide returns to that value.
        """
        state = self._state
        self._cleanup(context)  # closes the popup
        pending = bool(state['digits']) or self._shifted_original() is not None
        result = self._commit(context)  # applies the typed value or the sign / decimal change, if any
        if pending and 'FINISHED' not in result:
            return result  # the write failed; do not start a slide on a field in an unknown state
        shared.handoff = {
            'target': self._target, 'area': self._area, 'region': self._region,
            'mouse': (event.mouse_x, event.mouse_y),
            'mode': state['mode'], 'shift': state['shift'],
            'all_axes': state['all_axes'],
            'card': state['card'],  # where the popup was drawn, so the slide panel can stay there
        }
        try:
            bpy.ops.value_precision.slide('INVOKE_DEFAULT')
        except RuntimeError:
            pass  # the slide could not start; the popup is closed
        finally:
            shared.handoff = None  # never leave a stale handoff behind
        return {'FINISHED'} if pending else {'CANCELLED'}

    def _confirm(self, context):
        """Close the popup and apply the typed value. Returns the operator result set."""
        self._cleanup(context)
        return self._commit(context)

    def _shifted_original(self):
        """New display values for the field after a sign or decimal change with nothing typed.

        The popup starts out as the field's own value written the way you would type it (its
        digits, exponent and sign), although those digits are not shown. So changing only the
        sign negates the value, and changing only the exponent or divide / multiply moves its
        decimal point by the difference: 33.6 with the exponent raised from 1 to 3 becomes
        0.336. Typing a digit replaces the starting value.

        Returns one value per axis (a single value unless all axes are on), or None when
        nothing was changed, there is nothing to change (a value of 0), or the "Adjust
        Existing Value" preference is off.
        """
        if not self._adjust_existing:
            return None  # feature switched off in the preferences
        state = self._state
        negative0, mode0, shift0 = state['initial']
        exponent = lambda mode, shift: -shift if mode == _DIV else shift
        places = exponent(state['mode'], state['shift']) - exponent(mode0, shift0)
        flip = state['negative'] != negative0
        if not places and not flip:
            return None
        target = self._target
        if state['all_axes'] and state['multi']:
            values = target.display_values()
        else:
            values = [target.display()]
        if not any(values):
            return None
        return [shift_decimal(value, places, flip) for value in values]

    def _commit(self, context):
        """Write the typed value, or else the sign / decimal change, to the field.

        Returns the operator result set. With nothing typed and nothing changed the field is
        left exactly as it was.
        """
        state = self._state
        value = shifted_value(state['negative'], state['digits'], state['shift'], state['mode'])
        shifted = None
        if value is None:
            shifted = self._shifted_original()
            if shifted is None:
                return {'CANCELLED'}  # nothing typed and nothing changed: leave the field untouched
        try:
            every = state['all_axes'] and state['multi']
            if shifted is not None:
                if every:
                    self._target.write_display_values(shifted)
                else:
                    self._target.write(shifted[0])
            elif every:
                self._target.write_all(value)
            else:
                self._target.write(value)
            if every:
                for axis in range(self._target.count()):
                    self._target.autokey(context, axis)
            else:
                self._target.autokey(context)
        except (ReferenceError, AttributeError, TypeError, ValueError, RuntimeError, KeyError):
            self.report({'ERROR'}, 'The field changed or became invalid')
            return {'CANCELLED'}
        return {'FINISHED'}

    # ---- event handling ----------------------------------------------------------

    def modal(self, context, event):
        state = self._state
        kind = event.type
        x, y = event.mouse_region_x, event.mouse_region_y
        moving = kind in {'MOUSEMOVE', 'INBETWEEN_MOUSEMOVE'}

        # 0. Middle mouse switches to sliding from the same field.
        if kind == 'MIDDLEMOUSE' and event.value == 'PRESS':
            return self._to_slide(context, event)

        # 1. Scrubbing the bar takes priority over everything else.
        if state['dragging']:
            if moving:
                self._set_shift(context, self._cell(state, x))
                return {'RUNNING_MODAL'}
            if kind == 'LEFTMOUSE' and event.value == 'RELEASE':
                state['dragging'] = False
                state['bar_lock'] = None
                return {'RUNNING_MODAL'}

        # 2. Plain mouse movement and timers pass through so the UI stays responsive.
        if moving or kind in {'TIMER', 'TIMER_REPORT'}:
            return {'PASS_THROUGH'}

        # 3. Clicks: the ÷ / × switch, then the bar (starts scrubbing), then the rest of the
        #    popup (ignored). A click outside the popup confirms (handled further down).
        if kind == 'LEFTMOUSE' and event.value == 'PRESS':
            if state['mode_rects']:
                for rect, mode in zip(state['mode_rects'], (_DIV, _MUL)):
                    if self._inside(rect, x, y):
                        self._set_mode(context, mode)
                        return {'RUNNING_MODAL'}
            if state['all_rect'] and self._inside(state['all_rect'], x, y):
                state['all_axes'] = not state['all_axes']
                context.region.tag_redraw()
                return {'RUNNING_MODAL'}
            if state['sign_rects']:
                for rect, negative in zip(state['sign_rects'], (False, True)):
                    if self._inside(rect, x, y):
                        state['negative'] = negative
                        context.region.tag_redraw()
                        return {'RUNNING_MODAL'}
            if state['slider'] and self._inside(state['slider'], x, y):
                state['dragging'] = True
                state['bar_lock'] = state['bar_start']
                self._set_shift(context, self._cell(state, x))
                return {'RUNNING_MODAL'}
            if self._inside(state['card'], x, y):
                return {'RUNNING_MODAL'}  # clicking the popup itself never confirms

        # Everything below reacts to presses only; releases are swallowed.
        if event.value != 'PRESS':
            return {'RUNNING_MODAL'}

        # 4. Cancel.
        if kind in {'ESC', 'RIGHTMOUSE'}:
            self._cleanup(context)
            return {'CANCELLED'}

        # 5. Confirm. The trigger key confirms too, except when it is also assigned to the
        #    exponent or mode (e.g. trigger = Z with Z as "coarser"): then that job wins.
        busy = (kind in self._coarser or kind in self._finer
                or kind in {self._mode_key, self._sign_key, self._all_key})
        if kind in {'SPACE', 'RET', 'NUMPAD_ENTER'} or (kind == self._trigger and not busy
                                                        and not event.is_repeat):
            return self._confirm(context)
        if kind == 'LEFTMOUSE':  # a click outside the popup
            result = self._confirm(context)
            if self._passthrough and 'FINISHED' in result:
                return {'FINISHED', 'PASS_THROUGH'}  # also let the click do its normal job
            return result

        # 6. Typing, exponent and mode.
        if kind in _DIGITS:
            if len(state['digits']) < _MAX_DIGITS:
                state['digits'] += _DIGITS[kind]
        elif kind in {'MINUS', 'NUMPAD_MINUS'} or kind == self._sign_key:
            state['negative'] = not state['negative']
        elif kind == 'BACK_SPACE':
            state['digits'] = state['digits'][:-1]
        elif kind in self._coarser:
            self._set_shift(context, max(0 if state['is_int'] else -_TYPE_MAX_SHIFT, state['shift'] - 1))
        elif kind in self._finer:
            self._set_shift(context, min(_TYPE_MAX_SHIFT, state['shift'] + 1))
        elif kind == self._mode_key:
            self._set_mode(context, _DIV if state['mode'] == _MUL else _MUL)
        elif kind == self._all_key and state['multi']:
            state['all_axes'] = not state['all_axes']
        else:
            return {'RUNNING_MODAL'}  # unknown key: swallow it so nothing leaks to the editor
        context.region.tag_redraw()
        return {'RUNNING_MODAL'}

_KEYMAPS = []       # (keymap, item) pairs added at register time, removed on unregister
# --------------------------------------------------------------------------- registration

_CLASSES = (VP_Preferences, VP_OT_capture_key, VP_OT_entry, VP_OT_slide, VP_OT_basket_toggle, VP_OT_basket_clear)
_registered = []  # classes that really registered, so unregister never touches the others


def register():
    try:
        for cls in _CLASSES:
            bpy.utils.register_class(cls)
            _registered.append(cls)
        keyconfig = bpy.context.window_manager.keyconfigs.addon
        if keyconfig is None:  # background mode has no key configuration
            return
        # "User Interface" is consulted when the pointer is over a button, which is what makes
        # context.property available to invoke(); the default trigger is the grave accent key (`).
        keymap = keyconfig.keymaps.new('User Interface', space_type='EMPTY', region_type='WINDOW')
        item = keymap.keymap_items.new(VP_OT_entry.bl_idname, 'ACCENT_GRAVE', 'PRESS')
        _KEYMAPS.append((keymap, item))
        # The field basket: Shift+` adds / removes the hovered field, Alt+` empties it.
        item = keymap.keymap_items.new(VP_OT_basket_toggle.bl_idname, 'ACCENT_GRAVE', 'PRESS', shift=True)
        _KEYMAPS.append((keymap, item))
        item = keymap.keymap_items.new(VP_OT_basket_clear.bl_idname, 'ACCENT_GRAVE', 'PRESS', alt=True)
        _KEYMAPS.append((keymap, item))
        if _on_file_load not in bpy.app.handlers.load_post:
            bpy.app.handlers.load_post.append(_on_file_load)
        # Middle mouse: View2D handles it first for panning (sidebars, Properties, node editor), so
        # the slide entry goes to the head of those keymaps. Anything that is not a numeric field
        # returns PASS_THROUGH and native panning continues.
        for name in ('View2D Buttons List', 'View2D', 'Window'):
            keymap = keyconfig.keymaps.new(name=name, space_type='EMPTY')
            item = keymap.keymap_items.new(VP_OT_slide.bl_idname, 'MIDDLEMOUSE', 'PRESS', head=True)
            _KEYMAPS.append((keymap, item))
    except Exception:
        unregister()  # roll back whatever did register, then let the original error through
        raise


def unregister():
    for keymap, item in _KEYMAPS:
        try:
            keymap.keymap_items.remove(item)
        except (RuntimeError, ReferenceError):
            pass  # already gone, e.g. the key configuration was reloaded
    _KEYMAPS.clear()
    if _on_file_load in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_on_file_load)
    _basket.clear()
    for cls in reversed(_registered):
        try:
            bpy.utils.unregister_class(cls)
        except RuntimeError:
            pass  # not registered any more
    _registered.clear()
    release_shader()
