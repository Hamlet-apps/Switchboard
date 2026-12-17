"""What other servers call: building events and workflows' private webhook URLs."""
import json

from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .. import buildings, engine, worker
from ..models import Connection, Settings, Workflow


def _error(status, code, message):
    return JsonResponse({'error': {'code': code, 'message': message}}, status=status)


def healthz(request):
    return JsonResponse({'ok': True})


@csrf_exempt
@require_POST
def building_hook(request, token):
    """A building delivering an event (docs/PROTOCOL.md, section 4)."""
    connection = Connection.objects.filter(hook_token=token).exclude(status=Connection.PENDING).first()
    if connection is None:
        return _error(410, 'gone', 'This Switchboard no longer knows this connection.')
    if not buildings.verify_signature(connection, request.body, request.headers.get('X-Switchboard-Signature', '')):
        return _error(401, 'bad_signature', "The signature doesn't match.")
    try:
        envelope = json.loads(request.body)
    except ValueError:
        envelope = None
    if not isinstance(envelope, dict) or not envelope.get('id') or not envelope.get('type'):
        return _error(400, 'invalid_request', 'Expected an event with an id and a type.')
    event, runs = engine.receive_event(connection, envelope)
    return JsonResponse({'ok': True, 'duplicate': event is None, 'runs': len(runs)}, status=202)


def _signed_call(request, token):
    """A building calling one of the addresses under its webhook URL: (connection, body) or an error response."""
    connection = Connection.objects.filter(hook_token=token).exclude(status=Connection.PENDING).first()
    if connection is None:
        return None, _error(410, 'gone', 'This Switchboard no longer knows this connection.')
    if not buildings.verify_signature(connection, request.body, request.headers.get('X-Switchboard-Signature', '')):
        return None, _error(401, 'bad_signature', "The signature doesn't match.")
    try:
        body = json.loads(request.body) if request.body else {}
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return None, _error(400, 'invalid_request', 'Expected a JSON object.')
    return connection, body


@csrf_exempt
@require_POST
def building_resume(request, token, resume):
    """A building answering a step that waits for a person (docs/PROTOCOL.md, "Actions that wait")."""
    connection, body = _signed_call(request, token)
    if connection is None:
        return body
    outcome = engine.resume(connection, resume, body)
    if outcome == 'gone':
        return _error(410, 'gone', 'Nothing is waiting for this answer any more.')
    if outcome == 'busy':
        return _error(503, 'try_again', 'Not ready for the answer yet. Try again in a moment.')
    return JsonResponse({'ok': True})


@csrf_exempt
@require_POST
def building_workflows(request, token):
    """The workflows that start with one of a building's triggers, for the building to offer in
    its own settings (docs/PROTOCOL.md, "Events for one workflow")."""
    connection, body = _signed_call(request, token)
    if connection is None:
        return body
    type_ = body.get('trigger')
    if not isinstance(type_, str) or connection.trigger(type_) is None:
        return _error(422, 'invalid_params', 'Say which of your triggers: {"trigger": "<type>"}.')
    base = Settings.load().public_url.rstrip('/')
    found = [w for w in Workflow.objects.order_by('name', 'id') if engine.listens(w, connection.id, type_)]
    return JsonResponse({'workflows': [
        {'id': str(w.pk), 'name': w.name, 'enabled': w.enabled, 'url': f'{base}/workflows/{w.pk}/'} for w in found]})


def _webhook_data(request):
    """What a webhook trigger gives: the body (JSON, form or text), the query, when it came."""
    try:
        body = json.loads(request.body) if request.body else {}
    except ValueError:
        body = dict(request.POST.items()) if request.POST else request.body.decode('utf-8', 'replace')
    return {
        'body': body, 'query': dict(request.GET.items()),
        'received_at': timezone.localtime(timezone.now(), Settings.load().zone()).isoformat(timespec='seconds'),
    }


def _webhook_workflow(token):
    workflow = Workflow.objects.filter(hook_token=token).first()
    trigger = workflow.trigger if workflow else None
    return workflow if trigger and trigger.get('node') == 'webhook' else None


@csrf_exempt
@require_POST
def workflow_hook(request, token):
    """A workflow's "Incoming webhook" trigger (its production URL): any JSON (or text) starts it."""
    workflow = _webhook_workflow(token)
    if workflow is None:
        return _error(404, 'not_found', 'No workflow listens at this address.')
    if not workflow.enabled:
        return _error(409, 'paused', 'This workflow is paused.')
    if len(request.body) > 1_000_000:
        return _error(413, 'too_large', 'Send less than 1 MB.')
    run = engine.start_run(workflow, _webhook_data(request), 'Webhook · call received')
    worker.submit(run)
    return JsonResponse({'ok': True, 'run': run.pk}, status=202)


@csrf_exempt
@require_POST
def workflow_hook_test(request, token):
    """The webhook's test URL: answers only while the builder listens, and runs nothing.

    The call is handed to the builder as the trigger's sample, whether the workflow is on or not.
    """
    workflow = _webhook_workflow(token)
    if workflow is None:
        return _error(404, 'not_found', 'No workflow listens at this address.')
    if len(request.body) > 1_000_000:
        return _error(413, 'too_large', 'Send less than 1 MB.')
    caught = Workflow.objects.filter(pk=workflow.pk, test_until__gt=timezone.now()).update(
        test_call=_webhook_data(request), test_until=None)
    if not caught:
        return _error(404, 'not_listening',
                      'Nobody is testing this workflow right now. In the builder, open the webhook trigger and '
                      'press Test this step, then call this address again. To start the workflow, use its production URL.')
    return JsonResponse({'ok': True, 'test': True, 'message': 'Received. The workflow did not run; see the call in the builder.'})
