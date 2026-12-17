"""Running workflows.

`start_run` records a run with the trigger's data; `execute` follows the wiring from
the trigger (an If or Switch leaves by one of its outputs), writing a RunStep per step it does.
A step that hits a network error or a 5xx is tried again after `settings.STEP_RETRY_WAITS`; a
4xx fails at once. A step set to carry on when it doesn't work (`nodes.on_error_output`) goes
out of its Error output instead of failing the run. A failed run can be retried from the step
that failed (`retry`): earlier steps' results are kept, and every action call carries an
Idempotency-Key made from the run and the step, so nothing is ever done twice.
"""
import datetime
import hashlib
import logging
import secrets as tokens
import time

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from . import buildings, expressions, nodes, schema, templating, transform
from .buildings import BuildingError, Waiting
from .models import Connection, Event, Run, RunStep, Secret, Settings, Workflow

log = logging.getLogger(__name__)


class Stop(Exception):
    """A check didn't pass: the run ends here, on purpose."""


# What steps can read is a dict of each earlier step's output by uid. Under this key (not a
# uid: uids have no "$") it also carries the trigger, for settings filled from it.
TRIGGER = '$trigger'


def trigger_view(step, output):
    return {'node': step.get('node'), 'connection': step.get('connection'), 'data': output}


def _connections():
    return {c.id: c for c in Connection.objects.all()}


def _secrets():
    return {s.name: s.value for s in Secret.objects.all()}


def _redact(value, secrets):
    hidden = [v for v in secrets.values() if v]
    if not hidden:
        return value
    if isinstance(value, str):
        for secret in hidden:
            value = value.replace(secret, '••••')
        return value
    if isinstance(value, dict):
        return {k: _redact(v, secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(v, secrets) for v in value]
    return value


def idempotency_key(dedupe, uid):
    return 'sb_' + hashlib.sha256(f'{dedupe}:{uid}'.encode()).hexdigest()[:40]


def summarize(template, data):
    """"{person.name} reached level {level}" filled from an event's data."""
    import re
    return re.sub(r'\{([^{}]+)\}', lambda m: templating.text(templating.dig(data, m.group(1).strip())), template or '').strip()


# --- one step ------------------------------------------------------------------------------

def _settings_of(step, definition, ctx, secrets):
    """The step's settings, resolved and shaped. Raises BuildingError naming what's wrong."""
    stored = {**nodes.new_params(definition), **(step.get('params') or {})}
    plain = {p['key']: stored.get(p['key'], '') for p in definition['params'] if p.get('plain')}
    values = {}
    for param in definition['params']:
        if not nodes.visible(param, plain):
            continue
        value = templating.resolve(stored.get(param['key'], ''), ctx, secrets)
        if templating.is_empty(value) and param.get('from_trigger'):
            # Left empty: the field of the same building's trigger (PROTOCOL.md, "Settings filled from the trigger").
            trigger = ctx.get(TRIGGER) or {}
            if trigger.get('node') == 'event' and trigger.get('connection') == step.get('connection'):
                value = templating.dig(trigger.get('data') or {}, param['from_trigger'])
        try:
            value = templating.coerce(value, param.get('value_type') or param['type'])
        except ValueError as error:
            raise BuildingError(f'{param["label"]}: {error}.')
        if value is None:
            if param.get('required') and definition['node'] not in ('condition', 'if', 'switch'):
                raise BuildingError(f'{param["label"]} is empty. Check where this step gets it from.')
            continue
        values[param['key']] = value
    return values


def _headers(text):
    headers = {}
    for line in str(text or '').splitlines():
        if ':' in line:
            name, value = line.split(':', 1)
            if name.strip():
                headers[name.strip()] = value.strip()
    return headers


def perform(step, definition, ctx, connections, secrets, dedupe, resume_url=''):
    """Do one non-trigger step. Returns (output, what was sent, a short note).

    `resume_url` is given to a building's action that waits for a person; when the building
    then answers that it is waiting, this raises `Waiting` with `sent` set on it."""
    try:
        return _perform(step, definition, ctx, connections, secrets, dedupe, resume_url)
    except expressions.ExpressionError as error:
        raise BuildingError(str(error))


def _choices(step, definition, ctx, secrets):
    """The admin's choices as the building gets them: [{"value", "label"}], labels filled in."""
    out = []
    for choice in step.get('choices') or []:
        label = templating.text(templating.resolve(choice.get('label', ''), ctx, secrets)).strip()
        if not label:
            raise BuildingError(f'A {definition["branches"]["item"].lower()} has no text. Check where it gets it from.')
        out.append({'value': choice['id'], 'label': label[:60]})
    if not out:
        raise BuildingError(f'This step needs at least one {definition["branches"]["item"].lower()}.')
    return out


def _perform(step, definition, ctx, connections, secrets, dedupe, resume_url=''):
    if definition.get('missing'):
        raise BuildingError(definition['desc'])
    values = _settings_of(step, definition, ctx, secrets)
    node = definition['node']
    if node == 'condition':
        passed = templating.compare(values.get('left'), values.get('op', 'true'), values.get('right'))
        if not passed:
            raise Stop("Check didn't pass, so the workflow stopped here")
        return {'passed': True}, values, 'Check passed'
    if node == 'loop':
        items = values.get('list') or []
        if len(items) > settings.LOOP_LIMIT:
            raise BuildingError(f'This list has {len(items)} items. A For each goes through at most {settings.LOOP_LIMIT}.')
        return {'count': len(items), 'items': items}, {'list': f'{len(items)} items'}, f"{len(items)} item{'' if len(items) == 1 else 's'}"
    if node == 'if':
        result = templating.compare(values.get('left'), values.get('op', 'true'), values.get('right'))
        return {'result': result, 'branch': 'true' if result else 'false'}, values, 'True' if result else 'False'
    if node == 'switch':
        on = values.get('on')
        for case in step.get('cases') or []:
            first = templating.resolve(case.get('value', ''), ctx, secrets)
            if case.get('op') == 'between':
                hit = (templating.compare(on, 'gte', first)
                       and templating.compare(on, 'lte', templating.resolve(case.get('value2', ''), ctx, secrets)))
            else:
                hit = templating.compare(on, case.get('op') or 'eq', first)
            if hit:
                label = nodes.port_label(step, case['id'])
                return {'matched': True, 'branch': case['id'], 'case': label}, values, label
        return {'matched': False, 'branch': 'default', 'case': 'Otherwise'}, values, 'Otherwise'
    if node == 'fail':
        raise BuildingError(templating.text(values.get('message')).strip() or 'Stopped with an error.')
    if node in nodes.TRANSFORMS:
        try:
            output, note = transform.run(node, values, step, Settings.load().zone(), ctx, secrets)
        except ValueError as error:
            raise BuildingError(f'{error}.' if not str(error).endswith('.') else str(error))
        return output, values, note
    if node == 'http':
        body = values.get('body')
        output = buildings.http_request(values.get('method', 'POST'), str(values.get('url', '')).strip(),
                                        _headers(values.get('headers')), body)
        return output, {k: v for k, v in values.items()}, f"{output['status']}"
    if node == 'action':
        connection = connections[step['connection']]
        action = connection.action(step['key'])
        schema.check_params(definition, values)
        branches = definition.get('branches')
        if branches and branches['param']:
            values[branches['param']] = _choices(step, definition, ctx, secrets)
        key = '' if definition.get('lookup') else idempotency_key(dedupe, step['uid'])
        try:
            output = buildings.call_action(connection, action, values, key,
                                           resume_url if definition.get('waits') else '')
        except Waiting as waiting:
            waiting.sent = values
            raise
        schema.remember(connection, [f'"{definition["title"]}" answered differently from its manifest: {wrong}'
                                     for wrong in schema.mismatches(definition['out'], output)])
        if branches and resume_url:
            # In a run, the answer has to say which output to leave by. (A test of the step
            # alone has nobody to wait for, so there it may have none.)
            if output.get('branch') not in nodes.ports(step):
                raise BuildingError(f'{connection.name} didn\'t say which way to go on from here.')
        if branches and output.get('branch') in nodes.ports(step):
            return output, values, nodes.port_label(step, output['branch'])
        return output, values, connection.name
    raise BuildingError("This step can't run here.")


def perform_with_retries(step, definition, ctx, connections, secrets, dedupe, waits=None, resume_url=''):
    """`perform`, trying again on errors worth retrying. Returns (output, sent, note, tries)."""
    waits = settings.STEP_RETRY_WAITS if waits is None else waits
    tries = 0
    while True:
        tries += 1
        try:
            return (*perform(step, definition, ctx, connections, secrets, dedupe, resume_url), tries)
        except BuildingError as error:
            if error.retry and tries <= len(waits):
                time.sleep(waits[tries - 1])
                continue
            if tries > 1:
                error.args = (f'{error.args[0]} (after {tries} tries)',)
            error.tries = tries
            raise


# --- runs ------------------------------------------------------------------------------------

def start_run(workflow, trigger_output, label, event=None, is_test=False, from_failure=False):
    """Record a queued run. Returns None when this event already started one for the workflow."""
    steps = nodes.upgrade(workflow.steps)
    if not steps:
        return None
    run = Run(
        workflow=workflow, trigger_label=label[:200], event=event, is_test=is_test, from_failure=from_failure,
        steps=steps, context={steps[0]['uid']: trigger_output},
    )
    if event is not None and not is_test:
        run.dedupe = f'{event.connection_id}:{event.event_id}:{workflow.id}'
    try:
        with transaction.atomic():
            run.save()
    except IntegrityError:
        return None
    return run


class _Halt(Exception):
    """Ends a run from anywhere in the step tree."""

    def __init__(self, status, error='', uid='', wait_until=None):
        self.status, self.error, self.uid, self.wait_until = status, error, uid, wait_until


def resume_url(connection, token):
    """Where a building answers a step that waits for a person (PROTOCOL.md, "Actions that wait")."""
    hook = connection.webhook_url or f"{Settings.load().public_url.rstrip('/')}/hooks/building/{connection.hook_token}"
    return f'{hook}/resume/{token}'


def execute(run):
    """Work through a queued run. Safe to call from several workers: only one claims it.

    Steps that already have a result (the trigger, and everything before the failed step on
    a retry) are not done again; an If or Switch that already decided keeps its decision.
    A step is never done twice on one pass, so a loop in the wiring just ends the run.

    A "For each" step runs what its "Each item" output leads to once per item, then carries on
    from "When done". Each pass is an *iteration* ('3', or '3.2' for a loop inside a loop):
    results, stored outputs (`uid@3` in `Run.context`) and idempotency keys are kept per
    iteration, so a retry picks up at the item that failed.

    A building's action may wait for a person (a button to be pressed). The run is then parked
    as waiting with the step's result so far; `resume` gives the step its answer and queues
    the run again, and this picks up after it like after any finished step.
    """
    if not Run.objects.filter(pk=run.pk, status=Run.QUEUED).update(status=Run.RUNNING, started_at=timezone.now()):
        return None
    run.refresh_from_db()
    started = time.monotonic()
    connections, secrets = _connections(), _secrets()
    ctx = dict(run.context)
    done = set(run.step_results.filter(status=RunStep.OK).values_list('uid', 'iteration'))
    order = {'next': run.step_results.count(), 'steps': 0}
    steps = nodes.upgrade(run.steps)
    by_uid = {step['uid']: step for step in steps}

    def record(step, iteration, definition, **result):
        existing = RunStep.objects.filter(run=run, uid=step['uid'], iteration=iteration).first()
        if existing is None:
            index, order['next'] = order['next'], order['next'] + 1
        else:
            index = existing.index
        defaults = {'index': index, 'title': definition['title'], 'tries': 1, 'duration_ms': 0, 'sent': None,
                    'output': None, 'error': '', 'note': '', **result}
        RunStep.objects.update_or_create(run=run, uid=step['uid'], iteration=iteration, defaults=defaults)

    def follow(step, iteration, view):
        """Do a step, leave by one of its outputs, go where that leads, until the path ends.

        `view` is what steps here can read: each earlier step's output by uid (inside a loop,
        the loop's entry is the current item).
        """
        visited = set()
        while step is not None and step['uid'] not in visited:
            uid = step['uid']
            key = f'{uid}@{iteration}' if iteration else uid
            visited.add(uid)
            order['steps'] += 1
            if order['steps'] > settings.RUN_STEP_LIMIT:
                raise _Halt(Run.FAILED, f'Stopped after {settings.RUN_STEP_LIMIT} steps: that is more than one run may do.', uid)
            definition = nodes.describe(step, connections)
            if key in ctx and (uid, iteration) in done:
                output = ctx[key]
            elif key in ctx:            # the trigger: its data came with the run
                output = ctx[key]
                record(step, iteration, definition, status=RunStep.OK, output=output, note=run.trigger_label)
            else:
                began = time.monotonic()
                took = lambda: int((time.monotonic() - began) * 1000)  # noqa: E731
                dedupe = f'{run.dedupe}:{iteration}' if iteration else run.dedupe
                went_wrong = ''
                token, answer_at = tokens.token_urlsafe(24), ''
                if step.get('node') == 'action' and step.get('connection') in connections:
                    answer_at = resume_url(connections[step['connection']], token)
                try:
                    output, sent, note, tries = perform_with_retries(step, definition, view, connections, secrets, dedupe,
                                                                     resume_url=answer_at)
                except Waiting as waiting:
                    record(step, iteration, definition, status=RunStep.WAITING, output=waiting.output,
                           sent=_redact(getattr(waiting, 'sent', None), secrets), duration_ms=took(),
                           note='Waiting for an answer', resume_token=token)
                    until = timezone.now() + datetime.timedelta(seconds=definition.get('waits') or nodes.WAIT_DEFAULT)
                    raise _Halt(Run.WAITING, uid=uid, wait_until=until)
                except Stop as stop:
                    if iteration:   # inside a loop a Filter only passes over this item
                        record(step, iteration, definition, status=RunStep.STOPPED, duration_ms=took(),
                               note="Check didn't pass, so this item was skipped")
                        return
                    record(step, iteration, definition, status=RunStep.STOPPED, note=str(stop), duration_ms=took())
                    raise _Halt(Run.STOPPED)
                except BuildingError as failure:
                    went_wrong, tries = _redact(str(failure), secrets), getattr(failure, 'tries', 1)
                    if not nodes.on_error_output(step):
                        record(step, iteration, definition, status=RunStep.FAILED, error=went_wrong[:500],
                               tries=tries, duration_ms=took())
                        raise _Halt(Run.FAILED, str(failure), uid)
                    # Set to carry on: the run goes out of the Error output, which gets the message.
                    output, sent, note = nodes.error_output(went_wrong), None, "Didn't work, so it went out of Error"
                except Exception as crash:  # a bug in Switchboard must not leave the run "running" forever
                    log.exception('Run %s crashed at step %s', run.pk, uid)
                    message = f'Switchboard hit an unexpected problem: {crash}'
                    record(step, iteration, definition, status=RunStep.FAILED, error=message[:500], duration_ms=took())
                    raise _Halt(Run.FAILED, message, uid)
                ctx[key] = output
                shown = {'count': output['count']} if step.get('node') == 'loop' else output
                record(step, iteration, definition, status=RunStep.OK, output=shown, sent=_redact(sent, secrets), note=note,
                       tries=tries, duration_ms=took(), error=went_wrong[:500])
            view[uid] = output
            wires = step.get('next') or {}
            if step.get('node') == 'loop':
                items = output.get('items') or []
                for number, item in enumerate(items, start=1):
                    view[uid] = {'item': item, 'index': number, 'count': len(items)}
                    follow(by_uid.get(wires.get('each')), f'{iteration}.{number}' if iteration else str(number), view)
                view[uid] = {'item': items[-1] if items else None, 'index': len(items), 'count': len(items)}
            step = by_uid.get(wires.get(nodes.port_taken(step, output)))

    status, error, failed_uid, wait_until = Run.SUCCEEDED, '', '', None
    try:
        follow(steps[0] if steps else None, '',
               {TRIGGER: trigger_view(steps[0], ctx.get(steps[0]['uid']))} if steps else {})
    except _Halt as halt:
        status, error, failed_uid, wait_until = halt.status, halt.error, halt.uid, halt.wait_until
    if status == Run.WAITING:
        failed_uid = ''

    run.status, run.error, run.failed_uid = status, _redact(error, secrets)[:500], failed_uid
    run.context = ctx
    run.wait_until = wait_until
    run.finished_at = None if status == Run.WAITING else timezone.now()
    run.duration_ms += int((time.monotonic() - started) * 1000)
    run.save(update_fields=['status', 'error', 'failed_uid', 'context', 'finished_at', 'duration_ms', 'wait_until'])
    if status == Run.FAILED and not run.is_test and not run.from_failure:
        _announce_failure(run)
    return run


# --- steps that wait for a person --------------------------------------------------------------

def resume(connection, token, body):
    """A building answering a step that was waiting (PROTOCOL.md, "Actions that wait").

    Returns 'ok', 'gone' (nothing is waiting at this address any more) or 'busy' (the run
    hasn't finished parking yet: the building tries again in a moment).
    """
    result = (RunStep.objects.select_related('run').filter(resume_token=token, status=RunStep.WAITING).first()
              if token else None)
    if result is None:
        return 'gone'
    run = result.run
    step = nodes.find(run.steps, result.uid)
    if step is None or step.get('connection') != connection.id:
        return 'gone'
    if run.status == Run.RUNNING:
        return 'busy'
    if run.status != Run.WAITING:
        return 'gone'
    given = body.get('output') if isinstance(body.get('output'), dict) else {}
    definition = nodes.describe(step, {connection.id: connection})
    schema.remember(connection, [f'"{definition["title"]}" answered differently from its manifest: {wrong}'
                                 for wrong in schema.mismatches(definition.get('out'), given)])
    return 'ok' if _carry_on(run, result, step, {**(result.output or {}), **given}, body.get('branch')) else 'gone'


def _carry_on(run, result, step, output, branch):
    """Give a waiting step its answer and queue the run again. False when someone else got there first."""
    from . import worker
    if nodes.branching(step):
        if branch not in nodes.ports(step) or branch == 'error':
            return _end_wait(run, result, Run.FAILED, "The answer named a choice this step doesn't have.")
        output = {**output, 'branch': branch}
    note = nodes.port_label(step, branch) if nodes.branching(step) else 'Answered'
    if not RunStep.objects.filter(pk=result.pk, status=RunStep.WAITING).update(
            status=RunStep.OK, output=output, note=note[:300], resume_token=''):
        return False
    key = f'{result.uid}@{result.iteration}' if result.iteration else result.uid
    Run.objects.filter(pk=run.pk, status=Run.WAITING).update(
        status=Run.QUEUED, wait_until=None, context={**run.context, key: output})
    run.refresh_from_db()
    worker.submit(run)
    return True


def _end_wait(run, result, status, why):
    """A wait that ends the run: nobody answered (stopped), or the answer made no sense (failed)."""
    failed = status == Run.FAILED
    if not RunStep.objects.filter(pk=result.pk, status=RunStep.WAITING).update(
            status=RunStep.FAILED if failed else RunStep.STOPPED, resume_token='',
            error=why if failed else '', note='' if failed else why):
        return False
    Run.objects.filter(pk=run.pk, status=Run.WAITING).update(
        status=status, wait_until=None, finished_at=timezone.now(),
        error=why if failed else '', failed_uid=result.uid if failed else '')
    run.refresh_from_db()
    if failed and not run.is_test and not run.from_failure:
        _announce_failure(run)
    return True


def expire_waits(now=None):
    """Stop waiting where the answer never came: out of the step's "timeout" output when it has
    one, else the run ends there, logged as stopped. Returns how many waits ended."""
    now = now or timezone.now()
    ended = 0
    for run in Run.objects.filter(status=Run.WAITING, wait_until__lt=now):
        result = run.step_results.filter(status=RunStep.WAITING).first()
        step = nodes.find(run.steps, result.uid) if result else None
        if step is None:
            Run.objects.filter(pk=run.pk, status=Run.WAITING).update(status=Run.STOPPED, wait_until=None, finished_at=now)
        elif 'timeout' in nodes.ports(step):
            _carry_on(run, result, step, {**(result.output or {}), 'timed_out': True}, 'timeout')
        else:
            _end_wait(run, result, Run.STOPPED, 'Nobody answered in time, so the workflow stopped here')
        ended += 1
    return ended


def loop_sample(output):
    """What steps inside a loop see for its first item: the sample the builder shows."""
    items = (output or {}).get('items') or []
    return {'item': items[0] if items else None, 'index': 1, 'count': len(items)}


def retry(run):
    """Queue a failed run again. It carries on from the step that failed."""
    if run.status != Run.FAILED or not run.failed_uid:
        return False
    updated = Run.objects.filter(pk=run.pk, status=Run.FAILED).update(
        status=Run.QUEUED, error='', failed_uid='', retries=run.retries + 1, finished_at=None,
    )
    if updated:
        run.refresh_from_db()
    return bool(updated)


def _announce_failure(run):
    """Start the "A workflow failed" workflow the failed one chose in its details, else every
    one of them, so people can be told. A switched-off one isn't started."""
    from . import worker
    source = run.workflow
    if not source.report_failures:
        return
    if source.failures_to_id:
        chosen = source.failures_to
        listeners = [chosen] if (chosen.enabled and chosen.hears_failures and chosen.pk != source.pk) else []
    else:
        listeners = [w for w in Workflow.objects.filter(enabled=True).exclude(pk=source.pk) if w.hears_failures]
    if not listeners:
        return
    failed = nodes.find(run.steps, run.failed_uid)
    title = nodes.describe(failed, _connections())['title'] if failed else ''
    base = Settings.load().public_url.rstrip('/')
    data = {
        'workflow': {'name': run.workflow.name, 'id': run.workflow_id},
        'run': {'id': run.pk, 'url': f'{base}/runs/?run={run.pk}'},
        'step': title, 'error': run.error,
    }
    for workflow in listeners:
        started = start_run(workflow, data, f'{run.workflow.name} failed', from_failure=True)
        if started:
            worker.submit(started)


# --- triggers ---------------------------------------------------------------------------------

def event_label(connection, trigger, data):
    summary = summarize((trigger or {}).get('summary', ''), data)
    return f"{connection.name} · {summary or (trigger or {}).get('title') or 'event'}"


def receive_event(connection, envelope):
    """Store a building's event and start the workflows listening for it.

    Returns (event, runs); event is None for a duplicate.
    """
    from . import worker
    event_id = str(envelope.get('id') or '')[:120]
    type_ = str(envelope.get('type') or '')[:120]
    data = envelope.get('data') if isinstance(envelope.get('data'), dict) else {}
    trigger = connection.trigger(type_)
    try:
        with transaction.atomic():
            event = Event.objects.create(
                connection=connection, event_id=event_id, type=type_, payload=envelope,
                summary=event_label(connection, trigger, data)[:200],
            )
    except IntegrityError:
        return None, []
    Connection.objects.filter(pk=connection.pk).update(last_event_at=timezone.now())
    if trigger is None:
        schema.remember(connection, [f'It sent an event its manifest does not list: "{type_}"'])
    else:
        schema.remember(connection, [f'The event "{type_}" came differently from its manifest: {wrong}'
                                     for wrong in schema.mismatches(trigger.get('fields'), data)])
    runs = []
    for workflow in listeners(connection, type_):
        if not meant_for(envelope, workflow):
            continue        # the building chose another workflow for this one
        if _runaway(workflow, event):
            continue
        run = start_run(workflow, data, event.summary, event=event)
        if run:
            runs.append(run)
            worker.submit(run)
    return event, runs


def _runaway(workflow, event):
    """Switch a workflow off when it starts far too often.

    A building's actions set off events of their own (issuing a gift card sends "gift card
    issued"), so a workflow can end up starting itself round and round. Past the limit it is
    paused, and a failed run says why.
    """
    since = timezone.now() - datetime.timedelta(seconds=settings.RUNAWAY_WINDOW)
    if workflow.runs.filter(is_test=False, created_at__gte=since).count() < settings.RUNAWAY_LIMIT:
        return False
    Workflow.objects.filter(pk=workflow.pk).update(enabled=False, paused_at=timezone.now(), next_fire_at=None)
    Run.objects.create(
        workflow=workflow, status=Run.FAILED, trigger_label=event.summary[:200], steps=[], finished_at=timezone.now(),
        error=(f'Switched off: it started {settings.RUNAWAY_LIMIT} times in a minute, which looks like a loop. '
               'Check that none of its steps sets off its own trigger, then switch it back on.')[:500])
    log.warning('Workflow %s paused: %s runs in %ss', workflow.pk, settings.RUNAWAY_LIMIT, settings.RUNAWAY_WINDOW)
    return True


def meant_for(envelope, workflow):
    """Whether an event may start this workflow: the building can name the one workflow an
    event is for (PROTOCOL.md, "Events for one workflow")."""
    target = (envelope or {}).get('workflow')
    return target in (None, '') or str(target) == str(workflow.pk)


def trigger_events(workflow, step):
    """The stored events that this workflow's trigger would have started for, newest first."""
    events = Event.objects.filter(connection_id=step.get('connection'), type=step.get('key'))
    if workflow is None or not workflow.pk:
        return events
    # An event for one workflow carries its id; the rest are for every listener.
    return events.filter(Q(payload__workflow__isnull=True) | Q(payload__workflow=str(workflow.pk))
                         | Q(payload__workflow=workflow.pk) | Q(payload__workflow=''))


def listeners(connection, type_, enabled=True):
    return [w for w in Workflow.objects.filter(enabled=enabled) if listens(w, connection.id, type_)]


def listens(workflow, connection_id, type_):
    trigger = workflow.trigger
    return bool(trigger and trigger.get('node') == 'event' and trigger.get('connection') == connection_id
                and trigger.get('key') == type_)


def missed_events(workflow):
    """Events that came in for a paused workflow since it was paused, oldest first."""
    trigger = workflow.trigger
    if workflow.enabled or not trigger or trigger.get('node') != 'event' or not workflow.paused_at:
        return Event.objects.none()
    return (trigger_events(workflow, trigger).filter(received_at__gte=workflow.paused_at)
            .exclude(runs__workflow=workflow).order_by('received_at'))


def replay(workflow, events):
    from . import worker
    count = 0
    for event in events:
        data = event.payload.get('data') if isinstance(event.payload.get('data'), dict) else {}
        run = start_run(workflow, data, event.summary, event=event)
        if run:
            worker.submit(run)
            count += 1
    return count


def trigger_sample(workflow, step, definition):
    """Data to test with: the newest real thing this trigger saw, else the examples."""
    node = step.get('node')
    if node == 'event':
        event = trigger_events(workflow, step).first()
        if event and isinstance(event.payload.get('data'), dict):
            return event.payload['data'], True
    if node == 'webhook':
        last = workflow.runs.filter(is_test=False).first() if workflow.pk else None
        if last and isinstance(last.context.get(step['uid']), dict):
            return last.context[step['uid']], True
    sample = nodes.example_output(definition)
    now = timezone.localtime(timezone.now(), Settings.load().zone()).isoformat(timespec='seconds')
    for key in ('started_at', 'fired_at', 'received_at'):
        if key in sample:
            sample[key] = now
    return sample, False
