"""What every kind of step is: its name, settings and the fields it gives.

Built-in nodes are described here. Building nodes are generated from each connection's
manifest, so Switchboard has no code for any particular building.

A definition (also what the builder's JavaScript gets):

    {"id", "node", "connection", "key", "trigger", "title", "desc", "kind",
     "tile": {"icon"} or {"code", "bg", "fg"}, "params": [...], "out": [{"key", "example"}]}
"""
import re

from . import buildings, transform
from .templating import MAP_OPS, OPS, UNARY, expressions_in, flatten, is_empty, unflatten

TRIGGERS = ('manual', 'schedule', 'webhook', 'failure', 'event')

WEEKDAYS = [('mon', 'Monday'), ('tue', 'Tuesday'), ('wed', 'Wednesday'), ('thu', 'Thursday'),
            ('fri', 'Friday'), ('sat', 'Saturday'), ('sun', 'Sunday')]


def _choices(pairs):
    return [{'value': value, 'label': label} for value, label in pairs]


VALUE = {'key': 'value', 'label': 'Value', 'type': 'any', 'required': True,
         'placeholder': 'Drop a field here'}
DATE = {'key': 'date', 'label': 'Date', 'type': 'any',
        'placeholder': 'Drop a date field here, or leave it empty for now',
        'help': "Leave it empty to use the moment the step runs. Dates without a time zone are in your organization's."}


# Under "This" when the comparison is "is one of": the values go in one field, with commas.
ONE_OF_HINT = {'key': 'op', 'values': ['in', 'not_in'], 'placeholder': '4, 6',
               'help': 'Put commas between the values, like 4, 6. A list field from an earlier step works too.'}


BUILTIN = {
    'manual': {
        'trigger': True, 'icon': 'play_circle', 'kind': 'Basic trigger', 'title': 'Run it manually',
        'desc': 'Starts when someone presses Run now.',
        'params': [],
        'out': [('started_by', 'Andrew'), ('started_at', '2026-11-20T13:02:00-08:00')],
    },
    'schedule': {
        'trigger': True, 'icon': 'schedule', 'kind': 'Basic trigger', 'title': 'On a schedule',
        'desc': 'Starts on a timetable you set, like every Monday morning.',
        'params': [
            {'key': 'repeat', 'label': 'Repeat', 'type': 'choice', 'default': 'week', 'plain': True,
             'choices': _choices([('hour', 'Every hour'), ('day', 'Every day'), ('week', 'Every week')])},
            {'key': 'weekday', 'label': 'On', 'type': 'choice', 'default': 'mon', 'plain': True,
             'choices': _choices(WEEKDAYS), 'show_if': {'repeat': ['week']}},
            {'key': 'time', 'label': 'At', 'type': 'time', 'default': '08:00', 'plain': True,
             'help': 'In your organization\'s time zone. "Every hour" uses the minutes.'},
        ],
        'out': [('fired_at', '2026-11-23T08:00:00-08:00')],
    },
    'webhook': {
        'trigger': True, 'icon': 'webhook', 'kind': 'Basic trigger', 'title': 'Incoming webhook',
        'desc': 'Starts when anything sends JSON to its private URL.',
        'params': [],
        'out': [('body.name', 'Sam R.'), ('body.email', 'sam@example.org'), ('received_at', '2026-11-20T12:04:00-08:00')],
    },
    'failure': {
        'trigger': True, 'icon': 'notification_important', 'kind': 'Basic trigger', 'title': 'A workflow failed',
        'desc': 'Starts when another workflow fails, so you can tell someone. Each workflow\'s details say where its failures go.',
        'params': [],
        'out': [('workflow.name', 'Staff card by volunteer level'), ('workflow.id', 1), ('run.id', 142),
                ('run.url', 'https://switchboard.example.org/runs/?run=142'),
                ('step', 'Issue staff card'), ('error', "503 · Pavilion didn't answer after 3 tries")],
    },
    'condition': {
        'icon': 'filter_alt', 'kind': 'Logic', 'title': 'Filter',
        'desc': 'Only continues if the condition is true. Otherwise the workflow stops here, and the run is logged as stopped.',
        'params': [
            {'key': 'left', 'label': 'Check this field', 'type': 'string', 'required': True},
            {'key': 'op', 'label': 'It', 'type': 'choice', 'default': 'true', 'plain': True, 'choices': _choices(OPS)},
            {'key': 'right', 'label': 'This', 'type': 'string',
             'show_if': {'op': [op for op, _ in OPS if op not in UNARY]}, 'hint_if': ONE_OF_HINT},
        ],
        'out': [('passed', True)],
    },
    'if': {
        'icon': 'call_split', 'kind': 'Logic', 'title': 'If',
        'desc': 'Checks a condition and sends the run out of one of two outputs: True or False.',
        'params': [
            {'key': 'left', 'label': 'Check this field', 'type': 'string', 'required': True},
            {'key': 'op', 'label': 'It', 'type': 'choice', 'default': 'true', 'plain': True, 'choices': _choices(OPS)},
            {'key': 'right', 'label': 'This', 'type': 'string',
             'show_if': {'op': [op for op, _ in OPS if op not in UNARY]}, 'hint_if': ONE_OF_HINT},
        ],
        'out': [('result', True), ('branch', 'true')],
    },
    'switch': {
        'icon': 'alt_route', 'kind': 'Logic', 'title': 'Switch',
        'desc': 'Looks at one field and sends the run out of the first case that matches, or Otherwise when none does.',
        'params': [
            {'key': 'on', 'label': 'Look at this field', 'type': 'string', 'required': True},
        ],
        'out': [('matched', True), ('branch', 'case'), ('case', 'is 3')],
    },
    'loop': {
        'icon': 'repeat', 'kind': 'Logic', 'title': 'For each',
        'desc': 'Goes through a list. The steps wired to "Each item" run once for every item, then the workflow '
                'carries on from "When done". Inside the loop, a Filter skips to the next item.',
        'params': [
            {'key': 'list', 'label': 'List to go through', 'type': 'list', 'required': True,
             'help': 'Drop a list field here, like the people a lookup found. Text with commas in it works too.'},
        ],
        'out': [('item', ''), ('index', 1), ('count', 3)],
    },
    'http': {
        'icon': 'language', 'kind': 'HTTP request', 'title': 'Send an HTTP request',
        'desc': 'Calls any URL, like a Telegram bot or another service.',
        'params': [
            {'key': 'method', 'label': 'Method', 'type': 'choice', 'default': 'POST', 'plain': True,
             'choices': _choices([(m, m) for m in ('POST', 'GET', 'PUT', 'PATCH', 'DELETE')])},
            {'key': 'url', 'label': 'URL', 'type': 'string', 'required': True,
             'placeholder': 'https://api.telegram.org/bot…/sendMessage'},
            {'key': 'headers', 'label': 'Headers', 'type': 'text',
             'help': 'One per line, like "Authorization: Bearer …". Keep keys in Settings › Secrets and add them as {{secret.NAME}}.'},
            {'key': 'body', 'label': 'Body', 'type': 'text', 'help': 'JSON or plain text.',
             'show_if': {'method': ['POST', 'PUT', 'PATCH', 'DELETE']}},
        ],
        'out': [('status', 200), ('ok', True), ('body', '')],
    },
    'fail': {
        'icon': 'report', 'kind': 'Logic', 'title': 'Stop with an error',
        'desc': 'Stops the run and marks it failed with your message, so "A workflow failed" workflows hear about it.',
        'params': [
            {'key': 'message', 'label': 'Error message', 'type': 'string', 'required': True,
             'placeholder': 'Maria isn\'t in Pavilion yet',
             'help': 'Shown in Runs, and sent on to any "A workflow failed" workflow. You can drop fields into it.'},
        ],
        'out': [],
    },
    # --- Data
    'set': {
        'icon': 'edit_note', 'kind': 'Data', 'title': 'Set fields',
        'desc': 'Makes new fields from what earlier steps gave, like a full name from a first and last name.',
        'params': [],
        'out': [],
    },
    'to_number': {
        'icon': 'pin', 'kind': 'Data', 'title': 'Convert to a number',
        'desc': 'Turns text like "12.50" or "$1,200" into a number you can compare and calculate with.',
        'params': [VALUE],
        'out': [('value', 12.5)],
    },
    'to_integer': {
        'icon': 'counter_1', 'kind': 'Data', 'title': 'Convert to a whole number',
        'desc': 'Turns text or a number into a whole number, rounding it the way you choose.',
        'params': [VALUE,
                   {'key': 'rounding', 'label': 'If it has decimals', 'type': 'choice', 'default': 'round', 'plain': True,
                    'choices': _choices([('round', 'Round to the nearest (2.5 becomes 3)'), ('down', 'Round down (2.9 becomes 2)'),
                                         ('up', 'Round up (2.1 becomes 3)'), ('exact', 'Treat it as an error')])}],
        'out': [('value', 3)],
    },
    'to_text': {
        'icon': 'text_fields', 'kind': 'Data', 'title': 'Convert to text',
        'desc': 'Turns a number, yes/no or a list into text, with the number of decimals you want.',
        'params': [VALUE,
                   {'key': 'decimals', 'label': 'Decimal places', 'type': 'int', 'min': 0, 'max': 10,
                    'help': 'For numbers: 2 turns 12.5 into "12.50". Leave it empty to keep the number as it is.'},
                   {'key': 'group', 'label': 'Group thousands with commas (1,200)', 'type': 'bool', 'default': 'false',
                    'plain': True}],
        'out': [('value', '12.50')],
    },
    'to_bool': {
        'icon': 'toggle_on', 'kind': 'Data', 'title': 'Convert to yes or no',
        'desc': 'Turns yes/no, true/false, on/off or 1/0 into a yes-or-no value.',
        'params': [VALUE],
        'out': [('value', True)],
    },
    'calculate': {
        'icon': 'calculate', 'kind': 'Data', 'title': 'Calculate',
        'desc': 'Adds, subtracts, multiplies, divides or rounds a number.',
        'params': [
            {**VALUE, 'label': 'Number'},
            {'key': 'op', 'label': 'Do this', 'type': 'choice', 'default': 'add', 'plain': True,
             'choices': _choices([('add', 'Add'), ('subtract', 'Subtract'), ('multiply', 'Multiply by'),
                                  ('divide', 'Divide by'), ('remainder', 'Remainder after dividing by'),
                                  ('round', 'Round it')])},
            {'key': 'by', 'label': 'By', 'type': 'any', 'required': True,
             'show_if': {'op': ['add', 'subtract', 'multiply', 'divide', 'remainder']}},
            {'key': 'places', 'label': 'Decimal places', 'type': 'int', 'default': '0', 'min': 0, 'max': 10,
             'show_if': {'op': ['round']}},
        ],
        'out': [('value', 15)],
    },
    'change_text': {
        'icon': 'match_case', 'kind': 'Data', 'title': 'Change text',
        'desc': 'Changes capitals, tidies spaces, replaces words or shortens text.',
        'params': [
            {**VALUE, 'label': 'Text'},
            {'key': 'op', 'label': 'Do this', 'type': 'choice', 'default': 'title', 'plain': True,
             'choices': _choices([('title', 'Capitalize Each Word'), ('upper', 'MAKE IT UPPERCASE'),
                                  ('lower', 'make it lowercase'), ('trim', 'Remove extra spaces'),
                                  ('replace', 'Replace some text'), ('first', 'Keep only the start')])},
            {'key': 'find', 'label': 'Find', 'type': 'string', 'required': True, 'show_if': {'op': ['replace']}},
            {'key': 'replace', 'label': 'Replace with', 'type': 'string', 'show_if': {'op': ['replace']},
             'help': 'Leave it empty to take the text out. Capitals count: "Cafe" doesn\'t find "cafe".'},
            {'key': 'length', 'label': 'How many characters', 'type': 'int', 'required': True, 'min': 0,
             'show_if': {'op': ['first']}},
        ],
        'out': [('value', 'Maria Kowalski')],
    },
    # --- Date and time
    'date_change': {
        'icon': 'more_time', 'kind': 'Date and time', 'title': 'Change a date',
        'desc': 'Adds or takes away minutes, hours, days, months or years, like a reminder 2 days before a shift.',
        'params': [
            DATE,
            {'key': 'direction', 'label': 'Do this', 'type': 'choice', 'default': 'add', 'plain': True,
             'choices': _choices([('add', 'Add'), ('subtract', 'Take away')])},
            {'key': 'amount', 'label': 'How many', 'type': 'number', 'required': True, 'default': '1'},
            {'key': 'unit', 'label': 'Of', 'type': 'choice', 'default': 'days', 'plain': True,
             'choices': _choices(transform.UNITS)},
        ],
        'out': [('value', '2026-11-26T09:00:00-08:00')],
    },
    'date_format': {
        'icon': 'event_note', 'kind': 'Date and time', 'title': 'Format a date',
        'desc': 'Writes a date the way people read it, like "Monday, November 23, 2026", or picks out a part of it.',
        'params': [
            DATE,
            {'key': 'format', 'label': 'Write it like', 'type': 'choice', 'default': 'long', 'plain': True,
             'choices': transform.format_choices()},
        ],
        'out': [('value', 'Monday, November 23, 2026')],
    },
    'date_between': {
        'icon': 'date_range', 'kind': 'Date and time', 'title': 'Time between dates',
        'desc': 'Counts the whole days, hours or months from one date to another, like how long until a shift.',
        'params': [
            {**DATE, 'key': 'start', 'label': 'From'},
            {**DATE, 'key': 'end', 'label': 'To'},
            {'key': 'unit', 'label': 'Count in', 'type': 'choice', 'default': 'days', 'plain': True,
             'choices': _choices(transform.UNITS)},
        ],
        'out': [('value', 3)],
    },
}

# The picker's headings for the steps after the trigger, in order, with the steps under each.
CATEGORIES = [
    ('Logic', 'account_tree', ['condition', 'if', 'switch', 'loop', 'fail']),
    ('Data', 'data_object', ['set', 'to_number', 'to_integer', 'to_text', 'to_bool', 'calculate', 'change_text']),
    ('Date and time', 'calendar_month', ['date_change', 'date_format', 'date_between']),
    ('Web', 'language', ['http']),
]
TRIGGER_BASICS = ['manual', 'schedule', 'webhook', 'failure']
STEP_BASICS = [node for _, _, members in CATEGORIES for node in members]
BRANCHING = ('if', 'switch')
# Steps that only work values out: no side effects, so the builder may run them on sample data.
TRANSFORMS = tuple(CATEGORIES[1][2] + CATEGORIES[2][2])
# Steps that can carry on from an Error output instead of failing the run.
CAN_FAIL_ON = TRANSFORMS + ('http', 'action')


def _builtin(node):
    spec = BUILTIN[node]
    return {
        'id': node, 'node': node, 'connection': None, 'key': '', 'trigger': bool(spec.get('trigger')),
        'title': spec['title'], 'desc': spec['desc'], 'kind': spec['kind'], 'tile': {'icon': spec['icon']},
        'params': spec['params'], 'out': [{'key': k, 'example': v} for k, v in spec['out']],
        'group': next((name for name, _, members in CATEGORIES if node in members), spec['kind']),
        'can_fail_on': node in CAN_FAIL_ON,
    }


def _fields(items):
    out = []
    for f in items or []:
        if not isinstance(f, dict) or not f.get('key'):
            continue
        field = {'key': str(f['key']), 'type': str(f.get('type') or ''), 'example': f.get('example')}
        if field['type'] == 'list':
            field['items'] = _fields(f.get('items'))       # what a "For each" over it offers
        out.append(field)
    return out


def _limits(spec):
    """A param's limits in words, added to its help so people see them before they hit them."""
    words = []
    if isinstance(spec.get('max_length'), (int, float)):
        words.append(f"At most {int(spec['max_length'])} characters.")
    low, high = spec.get('min'), spec.get('max')
    if isinstance(low, (int, float)) and isinstance(high, (int, float)):
        words.append(f'Between {low:g} and {high:g}.')
    elif isinstance(low, (int, float)):
        words.append(f'At least {low:g}.')
    elif isinstance(high, (int, float)):
        words.append(f'At most {high:g}.')
    return ' '.join(words)


def _param(spec):
    choices = [c for c in spec.get('choices') or [] if isinstance(c, dict) and 'value' in c]
    out = {
        'key': str(spec['key']), 'label': str(spec.get('label') or spec['key']),
        'type': 'choice' if choices else str(spec.get('type') or 'string'),
        'required': bool(spec.get('required')),
        'help': ' '.join(part for part in (str(spec.get('help') or ''), _limits(spec)) if part),
    }
    for limit in ('min', 'max', 'max_length'):
        if isinstance(spec.get(limit), (int, float)) and not isinstance(spec.get(limit), bool):
            out[limit] = spec[limit]
    if choices:
        out['choices'] = [{'value': c['value'], 'label': str(c.get('label', c['value']))} for c in choices]
        out['value_type'] = str(spec.get('type') or 'string')
    if spec.get('default') is not None:
        out['default'] = spec['default']
    if not choices and isinstance(spec.get('options'), str) and spec['options']:
        out['options'] = spec['options']   # a list the building serves live: a dropdown in the builder
    if out['type'] == 'string' and spec.get('long') is True:
        out['type'], out['value_type'] = 'text', 'string'      # several lines: a taller box
    if isinstance(spec.get('from_trigger'), str) and spec['from_trigger']:
        out['from_trigger'] = spec['from_trigger']  # left empty, it takes this field of the building's own trigger
    return out


CHOICE_LIMIT = 12
PORT_KEY = re.compile(r'^[a-z][a-z0-9_]{0,23}$')
RESERVED_PORTS = ('main', 'error', 'default', 'true', 'false', 'each', 'done')
WAIT_DEFAULT, WAIT_MAX = 24 * 3600, 7 * 24 * 3600


def _branches(action):
    """An action's outputs when it has more than one (PROTOCOL.md, "Actions that branch"):
    {"param", "label", "item", "max", "also": [{"id", "label"}]}, or None."""
    spec = action.get('branches')
    if not isinstance(spec, dict):
        return None
    also = [{'id': b['key'], 'label': str(b.get('label') or b['key'])[:60]}
            for b in spec.get('also') or []
            if isinstance(b, dict) and isinstance(b.get('key'), str) and PORT_KEY.match(b['key']) and b['key'] not in RESERVED_PORTS]
    param = spec['param'] if isinstance(spec.get('param'), str) and spec['param'] else ''
    if not param and not also:
        return None
    limit = spec.get('max') if isinstance(spec.get('max'), int) and not isinstance(spec.get('max'), bool) else CHOICE_LIMIT
    return {'param': param, 'label': str(spec.get('label') or 'Choices')[:40], 'item': str(spec.get('item') or 'Choice')[:40],
            'max': max(1, min(limit, CHOICE_LIMIT)), 'also': also}


def _waits(action):
    """How many seconds an action that waits for a person may take (PROTOCOL.md, "Actions that
    wait"); 0 for an action that answers at once."""
    spec = action.get('waits')
    if spec is None or spec is False:
        return 0
    seconds = spec.get('seconds') if isinstance(spec, dict) else None
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or seconds <= 0:
        return WAIT_DEFAULT
    return int(max(60, min(seconds, WAIT_MAX)))


def _group(spec, name):
    """The heading a trigger or action sits under in the picker: the manifest's `group`, else
    the first word of its name ("staff_card.issue" -> "Staff card")."""
    given = spec.get('group')
    if isinstance(given, str) and given.strip():
        return given.strip()[:40]
    return name.split('.')[0].replace('_', ' ').capitalize()


def _event(connection, trigger):
    return {
        'group': _group(trigger, trigger['type']),
        'id': f"event:{connection.id}:{trigger['type']}", 'node': 'event', 'connection': connection.id,
        'key': trigger['type'], 'trigger': True,
        'title': str(trigger.get('title') or trigger['type']), 'desc': str(trigger.get('description') or ''),
        'kind': connection.name, 'tile': buildings.look(connection.building, connection.name, connection),
        'params': [], 'out': _fields(trigger.get('fields')), 'summary': str(trigger.get('summary') or ''),
        'targeted': trigger.get('targeted') is True,
    }


def _action(connection, action):
    lookup = action.get('kind') == 'lookup'
    return {
        'id': f"action:{connection.id}:{action['name']}", 'node': 'action', 'connection': connection.id,
        'key': action['name'], 'trigger': False, 'lookup': lookup, 'group': _group(action, action['name']),
        'title': str(action.get('title') or action['name']), 'desc': str(action.get('description') or ''),
        'kind': f"{connection.name} · {'Look up' if lookup else 'Action'}", 'building': connection.name,
        'tile': buildings.look(connection.building, connection.name, connection),
        'params': [_param(p) for p in action.get('params') or [] if isinstance(p, dict) and p.get('key')],
        'can_fail_on': True,
        'out': _fields(action.get('output')),
        'branches': _branches(action), 'waits': _waits(action),
    }


def _missing(step, why):
    return {
        'id': f"missing:{step.get('uid')}", 'node': step.get('node'), 'connection': step.get('connection'),
        'key': step.get('key', ''), 'trigger': step.get('node') in TRIGGERS, 'missing': True,
        'title': step.get('key') or 'Unknown step', 'desc': why, 'kind': 'Not available',
        'tile': {'icon': 'link_off'}, 'params': [], 'out': [],
    }


def describe(step, connections):
    """The definition behind one stored step. `connections` is {id: Connection}."""
    node = step.get('node')
    if node in BUILTIN:
        return _builtin(node)
    connection = connections.get(step.get('connection'))
    if node in ('event', 'action'):
        if connection is None:
            return _missing(step, 'The building this step used was disconnected.')
        found = connection.trigger(step.get('key')) if node == 'event' else connection.action(step.get('key'))
        if not found:
            return _missing(step, f'{connection.name} no longer offers this.')
        return _event(connection, found) if node == 'event' else _action(connection, found)
    return _missing(step, "Switchboard doesn't know this kind of step.")


def catalog(connections):
    """Everything the picker offers: {"triggers": [...sections], "steps": [...sections]}."""
    live = [c for c in connections if c.status != c.PENDING]

    def building(connection, items, word):
        return {
            'connection': connection.id, 'name': connection.name, 'instance': connection.instance,
            'tile': buildings.look(connection.building, connection.name, connection),
            'broken': connection.status == connection.BROKEN,
            'sub': f"{len(items)} {word}{'' if len(items) == 1 else 's'} · "
                   + ('needs reconnecting' if connection.status == connection.BROKEN else 'connected'),
            'items': items, 'groups': list(dict.fromkeys(item['group'] for item in items)),
        }

    return {
        'triggers': {
            'basics': [_builtin(n) for n in TRIGGER_BASICS],
            'buildings': [building(c, [_event(c, t) for t in c.triggers()], 'event') for c in live],
        },
        'steps': {
            'basics': [_builtin(n) for n in STEP_BASICS],
            'categories': [{'name': name, 'icon': icon} for name, icon, _ in CATEGORIES],
            'buildings': [building(c, [_action(c, a) for a in c.actions()], 'action') for c in live],
        },
    }


def new_params(definition):
    return {p['key']: p['default'] for p in definition['params'] if p.get('default') is not None}


def example_output(definition):
    """Sample data from the manifest's examples, for a step nobody has tested yet."""
    return unflatten((f['key'], f['example']) for f in definition['out'])


def sample_fields(definition, sample):
    """[(key, value)] the editor lists for a step: real test data when there is some."""
    if isinstance(sample, dict) and sample:
        return flatten(sample)
    return [(f['key'], f['example']) for f in definition['out']]


def visible(param, values):
    """Whether a setting applies given the other settings (`show_if`)."""
    for key, allowed in (param.get('show_if') or {}).items():
        if values.get(key, '') not in allowed:
            return False
    return True


# --- the step graph ---------------------------------------------------------------------------
# Steps are a flat list wired together like a patch panel. Every step has `next`, a map from
# each of its outputs to the uid of the step that output leads to:
#   most steps      {"main": uid}
#   If              {"true": uid, "false": uid}
#   Switch          {<case id>: uid, …, "default": uid}   with its cases in step["cases"]
#   For each        {"each": uid, "done": uid}
#   Stop with an error has none
#   a building's action that branches  {<choice id>: uid, …, <fixed output>: uid}   with the admin's
#                   choices in step["choices"] and the manifest's fixed outputs in step["also"]
# A step with "on_error": "branch" also has "error", the way the run goes when it doesn't work.
# An output can be left unconnected (the run ends there), and several outputs may lead to the
# same step. `x`/`y` are where the step sits on the canvas. The trigger is always first.

def ports(step):
    """The names of a step's outputs, in the order they are drawn."""
    if step.get('node') == 'if':
        return ['true', 'false']
    if step.get('node') == 'switch':
        return [case['id'] for case in step.get('cases') or []] + ['default']
    if step.get('node') == 'loop':
        return ['each', 'done']
    if step.get('node') == 'fail':
        return []
    if branching(step):
        own = [item['id'] for item in (step.get('choices') or []) + (step.get('also') or [])]
        return own + ['error'] if on_error_output(step) else own
    return ['main', 'error'] if on_error_output(step) else ['main']


def branching(step):
    """Whether this is a building's action with several outputs: the choices the admin wrote
    (`step["choices"]`: [{"id", "label"}]) and the ones its manifest always has (`step["also"]`).
    Both are kept on the step (views.builder.clean_steps) so its outputs can be read without
    the manifest."""
    return step.get('node') == 'action' and bool(step.get('choices') or step.get('also'))


def on_error_output(step):
    """Whether a step carries on from its Error output when it doesn't work, instead of
    failing the run (`"on_error": "branch"`)."""
    return step.get('on_error') == 'branch' and step.get('node') in CAN_FAIL_ON


def error_output(message):
    """What a step that didn't work gives the steps on its Error output."""
    return {'error': message, 'branch': 'error'}


def port_taken(step, output):
    """The output a run left a finished step by."""
    node = step.get('node')
    if node == 'loop':
        return 'done'
    if on_error_output(step) and isinstance(output, dict) and output.get('branch') == 'error':
        return 'error'
    if node in BRANCHING or branching(step):
        return (output or {}).get('branch') if isinstance(output, dict) else None
    return 'main'


def from_trigger(param, step, trigger_step, trigger_definition):
    """Whether a setting left empty is filled from the trigger (PROTOCOL.md, "Settings filled
    from the trigger"): the param names a field, and the workflow starts with an event of the
    same building that carries it."""
    key = param.get('from_trigger')
    return bool(key and trigger_step is not step and trigger_step.get('node') == 'event'
                and trigger_step.get('connection') == step.get('connection')
                and any(f['key'] == key for f in trigger_definition.get('out') or []))


def new_cases():
    return [{'id': 'c1', 'op': 'eq', 'value': '', 'value2': '', 'label': ''}]


def port_label(step, port):
    """What an output is called on the canvas and in the run log."""
    if port == 'error' and on_error_output(step):
        return 'Error'
    if step.get('node') == 'if':
        return 'True' if port == 'true' else 'False'
    if step.get('node') == 'loop':
        return 'Each item' if port == 'each' else 'When done'
    if branching(step):
        item = next((i for i in (step.get('choices') or []) + (step.get('also') or []) if i['id'] == port), None)
        # A label may hold fields; on the canvas and in the run log they show as an ellipsis.
        return (re.sub(r'\{\{[^{}]+\}\}', '…', item.get('label') or '').strip() or 'No name yet') if item else ''
    if step.get('node') != 'switch':
        return ''
    if port == 'default':
        return 'Otherwise'
    case = next((c for c in step.get('cases') or [] if c['id'] == port), None)
    if case is None:
        return ''
    if case.get('label'):
        return case['label']
    words = dict(MAP_OPS).get(case.get('op'), 'is')
    if case.get('op') == 'between':
        return f"{words} {case.get('value', '')} and {case.get('value2', '')}"
    return f"{words} {case.get('value', '')}".strip()


def upgrade(steps):
    """Steps in today's shape. Older workflows kept a plain list, or a tree with `branches`
    inside If and Switch steps; both are rewired into the graph here (without positions: the
    builder lays those out)."""
    steps = steps or []
    if all('next' in step for step in steps):
        return steps
    if any('next' in step for step in steps):       # wired, with a step or two missing its map
        return [step if 'next' in step else {**step, 'next': {}} for step in steps]
    out = []

    def build(items, dangling):
        """Add `items` in order, joined to the open outputs in `dangling`; returns the open
        outputs they leave behind."""
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict) or 'uid' not in item:
                continue
            step = {k: v for k, v in item.items() if k != 'branches'}
            step['next'] = {}
            out.append(step)
            for source, port in dangling:
                source['next'][port] = step['uid']
            if item.get('node') in BRANCHING:
                branches = [b for b in item.get('branches') or [] if isinstance(b, dict)] if isinstance(item.get('branches'), list) else []
                if item['node'] == 'switch':
                    step['cases'] = [{k: b.get(k, '') for k in ('id', 'op', 'value', 'value2', 'label')}
                                     for b in branches if b.get('id') != 'default']
                dangling = []
                for port in ports(step):
                    branch = next((b for b in branches if b.get('id') == port), {})
                    dangling += build(branch.get('steps'), [(step, port)])
            else:
                dangling = [(step, 'main')]
        return dangling

    build(steps, [])
    return out


def walk(steps):
    return iter(upgrade(steps))


def find(steps, uid):
    return next((step for step in upgrade(steps) if step.get('uid') == uid), None)


def reachable(steps):
    """The steps a run can get to from the trigger, nearest first."""
    steps = upgrade(steps)
    by_uid = {step['uid']: step for step in steps}
    seen, queue = [], [steps[0]['uid']] if steps else []
    while queue:
        uid = queue.pop(0)
        if uid in seen or uid not in by_uid:
            continue
        seen.append(uid)
        queue += [target for target in (by_uid[uid].get('next') or {}).values() if target]
    return [by_uid[uid] for uid in seen]


def before(steps, uid):
    """The steps whose output `uid` can use: every step a run may have passed through on its
    way there, nearest to the trigger first."""
    steps = upgrade(steps)
    parents = {}
    for step in steps:
        for target in (step.get('next') or {}).values():
            parents.setdefault(target, []).append(step['uid'])
    found, queue = set(), list(parents.get(uid, []))
    while queue:
        current = queue.pop()
        if current not in found and current != uid:
            found.add(current)
            queue += parents.get(current, [])
    return [step for step in reachable(steps) if step['uid'] in found]


def _from(by_uid, start):
    """Every step a run can reach from `start` (inclusive)."""
    seen, queue = [], [start] if start else []
    while queue:
        uid = queue.pop(0)
        if uid in seen or uid not in by_uid:
            continue
        seen.append(uid)
        queue += [t for t in (by_uid[uid].get('next') or {}).values() if t]
    return [by_uid[uid] for uid in seen]


def would_loop(steps, source, target):
    """Whether wiring source -> target would let a run come back round to `source`."""
    by_uid = {step['uid']: step for step in steps}
    seen, queue = set(), [target]
    while queue:
        uid = queue.pop()
        if uid == source:
            return True
        if uid in seen or uid not in by_uid:
            continue
        seen.add(uid)
        queue += [t for t in (by_uid[uid].get('next') or {}).values() if t]
    return False


def _expression_problems(step, definition, uids):
    """Expressions in a step's settings that can't be read, or that name a step that isn't there."""
    from . import expressions
    stored = list((step.get('params') or {}).values())
    stored += [case.get(key, '') for case in step.get('cases') or [] for key in ('value', 'value2')]
    stored += [choice.get('label', '') for choice in step.get('choices') or []]
    stored += [field.get('value', '') for field in step.get('fields') or []]
    found = []
    for value in stored:
        for inner in expressions_in(value):
            try:
                expressions.parse(inner)
            except expressions.ExpressionError as error:
                found.append(f'"{definition["title"]}": {{{{ {inner.strip()} }}}} can\'t be read. {str(error).rstrip(".")}.')
                continue
            for root, _path in expressions.references(inner):
                if root not in uids:
                    found.append(f'"{definition["title"]}": {{{{ {inner.strip()} }}}} uses "{root}", '
                                 'which isn\'t a step in this workflow. Drag the field in from the left instead.')
    return found


def problems(steps, connections):
    """Why a workflow can't run yet, in plain words. Empty when it can.

    Only steps wired to the trigger count: a step left unconnected on the canvas never runs.
    """
    steps = upgrade(steps)
    if not steps:
        return ['Add a trigger first.']
    found = []
    uids = {step['uid'] for step in steps} | {'secret'}
    first = describe(steps[0], connections)
    if not first['trigger']:
        found.append('The first step has to be a trigger.')
    for index, step in enumerate(reachable(steps)):
        definition = describe(step, connections)
        if definition.get('missing'):
            found.append(f'"{definition["title"]}": {definition["desc"]}')
            continue
        if index > 0 and definition['trigger']:
            found.append(f'"{definition["title"]}" is a trigger. Only the first step can be one.')
        values = {**new_params(definition), **(step.get('params') or {})}
        for param in definition['params']:
            if is_empty(values.get(param['key'])) and from_trigger(param, step, steps[0], first):
                continue        # filled from the trigger when the run starts
            if param.get('required') and visible(param, values) and is_empty(values.get(param['key'])):
                found.append(f'"{definition["title"]}" needs {param["label"].lower()}.')
            elif step.get('node') == 'action' and visible(param, values):
                from . import schema
                wrong = schema.literal_problem(param, values.get(param['key']))
                if wrong:
                    found.append(f'"{definition["title"]}": {param["label"].lower()} {wrong}.')
        if step.get('node') == 'loop':
            by_uid = {s['uid']: s for s in steps}
            inside = {s['uid'] for s in _from(by_uid, (step.get('next') or {}).get('each'))}
            after = {s['uid'] for s in _from(by_uid, (step.get('next') or {}).get('done'))}
            if inside & after:
                shared = describe(by_uid[sorted(inside & after)[0]], connections)['title']
                found.append(f'"{shared}" is wired both inside a For each and after it. '
                             'Give the loop\'s two outputs their own steps.')
        if step.get('node') == 'switch':
            for case in step.get('cases') or []:
                if is_empty(case.get('value')):
                    found.append('A Switch case has nothing to compare with.')
        wanted = definition.get('branches') or {}
        if wanted.get('param'):
            item = wanted['item'].lower()
            if not step.get('choices'):
                found.append(f'"{definition["title"]}" needs at least one {item}.')
            elif any(is_empty(choice.get('label')) for choice in step['choices']):
                found.append(f'"{definition["title"]}": every {item} needs some text.')
        found += _expression_problems(step, definition, uids)
        if step.get('node') == 'set' and not any(str(f.get('name') or '').strip() for f in step.get('fields') or []):
            found.append('"Set fields" needs at least one field with a name.')
        connection = connections.get(step.get('connection'))
        if connection is not None and connection.status == connection.BROKEN:
            found.append(f'{connection.name} needs reconnecting.')
    return list(dict.fromkeys(found))
