"""Request-boundary audit for a dedicated, single-process research runner.

Instrumentation observes production calls and always delegates to their original
implementations. Offline mode replaces only HTTP transport, never ModelWork or
ImageJudge behavior. No authorization headers or raw provider error bodies persist.
"""
from __future__ import annotations
import base64
import copy
import contextvars
import io
import json
import os
import threading
import time
from collections import Counter
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation

from PIL import Image
from bestseller_monitor import matching, sku_lifecycle
from tools.sku_baseline_io import now, read_json, save_json

TOKEN_FIELDS = ('prompt_tokens', 'completion_tokens', 'total_tokens',
                'prompt_cache_hit_tokens', 'prompt_cache_miss_tokens')
RECONCILIATION_FILE = 'supplier-reconciliation.json'
RECONCILIATION_STATUSES = {
    'supplier_billed_response_unrecoverable',
    'supplier_not_billed',
}


class Paused(Exception):
    pass


class BytesResponse:
    def __init__(self, raw):
        self.raw = raw
        self.status = 200

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, size):
        return self.raw[:size]


class OfflineHTTP:
    """Explicit fixture response streams, independently indexed per candidate set."""
    def __init__(self, fixture, rows):
        self.fixture = fixture
        self.indices = Counter((r['set_id'], r['kind']) for r in rows if r['state'] != 'intent')
        self._lock = threading.Lock()

    def send(self, request, timeout, *, set_id, kind):
        payload = json.loads(request.data)
        with self._lock:
            index = self.indices[(set_id, kind)]
            self.indices[(set_id, kind)] += 1
        scoped = self.fixture.get('sets', {}).get(set_id, self.fixture)
        sequence = scoped.get('responses', {}).get(kind, [])
        item = sequence[index] if index < len(sequence) else None
        if item is None and kind == 'verify':
            data = payload['messages'][1]['content'][0]['image_url']['url']
            with Image.open(io.BytesIO(base64.b64decode(data.split(',', 1)[1]))) as image:
                colors = {(255, 0, 0): 'red', (0, 255, 0): 'green', (0, 0, 255): 'blue'}
                value = dict(colors=[colors[image.convert('RGB').getpixel((i * 50 + 25, 25))] for i in range(5)])
            item = dict(value=value)
        if item is None:
            raise ValueError('offline response stream exhausted')
        if item.get('interrupt'):
            raise KeyboardInterrupt()
        if item.get('transport_error'):
            raise OSError('synthetic transport failure')
        if 'raw' in item:
            return BytesResponse(item['raw'].encode('utf-8'))
        usage = item.get('usage', scoped.get('usage', self.fixture.get('usage')))
        body = dict(choices=[dict(message=dict(content=json.dumps(item['value'])))])
        if usage is not None:
            body['usage'] = usage
        return BytesResponse(json.dumps(body).encode('utf-8'))


def token_values(usage):
    usage = usage if isinstance(usage, dict) else {}
    return {field: value if type(value := usage.get(field)) is int and value >= 0 else None for field in TOKEN_FIELDS}


def validate_pricing(pricing):
    if not isinstance(pricing, dict) or pricing.get('confirmed') is not True or not all(
            pricing.get(k) for k in ('source', 'effective_at', 'currency', 'models')):
        raise ValueError('confirmed pricing source, effective_at, currency and models required')
    for model in pricing['models']:
        if not model.get('endpoint') or not model.get('model'):
            raise ValueError('pricing requires exact endpoint/model')
        for field in ('input_per_million', 'cached_input_per_million', 'output_per_million', 'request_reserve'):
            try:
                value = Decimal(str(model[field]))
                if not value.is_finite() or value < 0 or (field == 'request_reserve' and value == 0):
                    raise ValueError('invalid price')
            except (KeyError, ValueError, InvalidOperation):
                raise ValueError('invalid or incomplete pricing rates/reserve') from None
    pairs = [(m['endpoint'], m['model']) for m in pricing['models']]
    if len(pairs) != len(set(pairs)):
        raise ValueError('duplicate pricing model')
    return pricing


def _reconciliation_records(output):
    path = output / RECONCILIATION_FILE
    if not path.exists():
        return []
    value = read_json(path)
    if isinstance(value, dict) and isinstance(value.get('records'), list):
        return value['records']
    return [value]


def _save_reconciliation_records(output, records):
    if len(records) == 1:
        value = records[0]
    else:
        value = dict(schema=2, status='multiple', records=records, latest=records[-1])
    save_json(output / RECONCILIATION_FILE, value)


def _reconciliation_view(records):
    if not records:
        return None
    if len(records) == 1:
        return records[0]
    return dict(schema=2, status='multiple', records=records, latest=records[-1])


def reconcile_unknown(output, *, request_id, request_digest, supplier_requests,
                      supplier_tokens, supplier_bill, supplier_currency, expected_currency=None,
                      status='supplier_billed_response_unrecoverable'):
    """Record one explicit supplier reconciliation without fabricating a response."""
    output = output.resolve()
    request_path = output / 'requests.json'
    reconciliation_path = output / RECONCILIATION_FILE
    rows = read_json(request_path) if request_path.exists() else []
    if type(request_id) is not int or request_id <= 0:
        raise ValueError('reconciliation request id must be a positive integer')
    if not isinstance(request_digest, str) or not request_digest:
        raise ValueError('reconciliation request digest is required')
    if type(supplier_requests) is not int or supplier_requests <= 0:
        raise ValueError('supplier request count must be a positive integer')
    if type(supplier_tokens) is not int or supplier_tokens < 0:
        raise ValueError('supplier token count must be a non-negative integer')
    try:
        bill = Decimal(str(supplier_bill))
    except (InvalidOperation, TypeError):
        raise ValueError('supplier bill must be finite and non-negative') from None
    if not bill.is_finite() or bill < 0:
        raise ValueError('supplier bill must be finite and non-negative')
    if not isinstance(supplier_currency, str) or not supplier_currency:
        raise ValueError('supplier currency is required')
    if expected_currency is not None and supplier_currency != expected_currency:
        raise ValueError('supplier currency does not match pricing currency')
    if status not in RECONCILIATION_STATUSES:
        raise ValueError('unsupported supplier reconciliation status')
    row = next((item for item in rows if item.get('id') == request_id), None)
    if row is None:
        raise ValueError('reconciliation request id not found')
    if row.get('request_digest') != request_digest:
        raise ValueError('reconciliation request digest mismatch')
    if row.get('state') not in ('uncertain', 'reconciled_unknown'):
        raise ValueError('only an uncertain request can be reconciled')
    known_billable_rows = sum(
        1 for item in rows
        if item.get('state') == 'response'
        or item.get('cost_status') == 'supplier_billed_response_unrecoverable'
    )
    known_tokens = sum((item.get('tokens', {}).get('total_tokens') or 0) for item in rows)
    if supplier_requests < known_billable_rows or supplier_tokens < known_tokens:
        raise ValueError('supplier aggregate is smaller than the known billable ledger')

    supplier = dict(requests=supplier_requests, tokens=supplier_tokens,
                    cost=str(bill), currency=supplier_currency)
    identity = dict(request_id=request_id, request_digest=request_digest)
    records = _reconciliation_records(output)
    for existing in records:
        if existing.get('local') == identity:
            if (existing.get('supplier') != supplier or existing.get('status') != status):
                raise ValueError('conflicting supplier reconciliation already exists')
            if row.get('state') != 'reconciled_unknown' or row.get('cost_status') != status:
                row.update(state='reconciled_unknown', cost_status=status)
                save_json(request_path, rows)
            return existing

    record = dict(schema=1, status=status,
                  reconciled_at=now(), local=identity, supplier=supplier,
                  note=('Supplier billing confirmed; response body and per-request usage were not recovered.'
                        if status == 'supplier_billed_response_unrecoverable'
                        else 'Supplier account confirmed no additional billing; response body and per-request usage were not recovered.'))
    row.update(state='reconciled_unknown', cost_status=status,
               reconciled_at=record['reconciled_at'], reconciliation_file=RECONCILIATION_FILE)
    save_json(request_path, rows)
    records.append(record)
    _save_reconciliation_records(output, records)
    return record


class RequestLedger:
    def __init__(self, output, *, fixture=None, pricing=None, max_calls=None, budget=None,
                 allow_reconciled_recovery=False):
        self.path = output / 'requests.json'
        self.rows = read_json(self.path) if self.path.exists() else []
        self.pricing = pricing
        self.max_calls = max_calls
        self.budget = Decimal(str(budget)) if budget is not None else None
        self.allow_reconciled_recovery = allow_reconciled_recovery
        self._lock = threading.RLock()
        # ContextVars are copied into the SKU matching worker threads by the
        # production executor. Thread-local state would disappear there.
        self._set_id_context = contextvars.ContextVar(
            f'sku_baseline_set_id_{id(self)}', default=None)
        self._kind_context = contextvars.ContextVar(
            f'sku_baseline_kind_{id(self)}', default=None)
        self._task_context = contextvars.ContextVar(
            f'sku_baseline_task_{id(self)}', default=None)
        self._pause_reason = None
        self.on_task = None
        self.reconciliation = _reconciliation_view(_reconciliation_records(output))
        self.offline = OfflineHTTP(fixture, self.rows) if fixture is not None else None
        if any(r['state'] in ('intent', 'uncertain') for r in self.rows):
            self.pause_reason = 'request_requires_reconciliation'
        elif (self.reconciliation and any(r['state'] == 'reconciled_unknown' for r in self.rows)
              and not allow_reconciled_recovery):
            self.pause_reason = 'recovery_authorization_required'
        self.flush()

    @property
    def set_id(self):
        return self._set_id_context.get()

    @set_id.setter
    def set_id(self, value):
        self._set_id_context.set(value)

    @property
    def kind(self):
        return self._kind_context.get()

    @kind.setter
    def kind(self, value):
        self._kind_context.set(value)

    @property
    def task(self):
        return copy.deepcopy(self._task_context.get())

    @task.setter
    def task(self, value):
        self._task_context.set(copy.deepcopy(value))

    @property
    def pause_reason(self):
        with self._lock:
            return self._pause_reason

    @pause_reason.setter
    def pause_reason(self, value):
        with self._lock:
            if value is not None or self._pause_reason is None:
                self._pause_reason = value

    def flush(self):
        with self._lock:
            self._flush_locked()

    def _flush_locked(self):
        save_json(self.path, self.rows)

    def model_price(self, endpoint, model):
        if self.pricing:
            return next((m for m in self.pricing['models'] if m['endpoint'] == endpoint and m['model'] == model), None)
        return None

    def spent(self):
        with self._lock:
            return sum((Decimal(r['estimated_cost']) for r in self.rows if r.get('estimated_cost') is not None), Decimal(0))

    def audit_accounting(self):
        with self._lock:
            if self.pause_reason or not self.pricing:
                return
            if any(r.get('estimated_cost') is None
                   and r.get('cost_status') not in RECONCILIATION_STATUSES
                   for r in self.rows):
                self.pause_reason = 'usage_or_cost_unknown'
            elif any(r.get('estimated_cost') is not None
                     and Decimal(r['estimated_cost']) > Decimal(str(self.model_price(r['endpoint'], r['model'])['request_reserve']))
                     for r in self.rows):
                self.pause_reason = 'request_reserve_exceeded'
            elif self.budget is not None and self.spent() >= self.budget:
                self.pause_reason = 'budget_limit'

    def gate(self, endpoint, model):
        with self._lock:
            self.audit_accounting()
            if self.pause_reason:
                raise Paused(self.pause_reason)
            if self.max_calls is not None and len(self.rows) >= self.max_calls:
                self.pause_reason = 'call_limit'
            if self.pricing:
                price = self.model_price(endpoint, model)
                if price is None:
                    self.pause_reason = 'pricing_model_missing'
                elif any(r.get('estimated_cost') is None
                         and r.get('cost_status') not in RECONCILIATION_STATUSES
                         for r in self.rows):
                    self.pause_reason = 'usage_or_cost_unknown'
                elif self.budget is not None and self.spent() + Decimal(str(price['request_reserve'])) > self.budget:
                    self.pause_reason = 'budget_reserve_limit'
            if self.pause_reason:
                raise Paused(self.pause_reason)

    def estimate(self, row):
        price = self.model_price(row['endpoint'], row['model'])
        tokens = row['tokens']
        if price is None:
            return None
        prompt, completion = tokens['prompt_tokens'], tokens['completion_tokens']
        hit, miss = tokens['prompt_cache_hit_tokens'], tokens['prompt_cache_miss_tokens']
        if prompt is None or completion is None:
            return None
        if Decimal(str(price['input_per_million'])) == Decimal(str(price['cached_input_per_million'])):
            hit, miss = 0, prompt
        elif hit is None or miss is None or hit + miss != prompt:
            return None
        value = (Decimal(miss) * Decimal(str(price['input_per_million'])) +
                 Decimal(hit) * Decimal(str(price['cached_input_per_million'])) +
                 Decimal(completion) * Decimal(str(price['output_per_million']))) / Decimal(1000000)
        return str(value)

    def send(self, original, request, timeout):
        payload = json.loads(request.data)
        context = dict(set_id=self.set_id, kind=self.kind, task=self.task)
        with self._lock:
            self.gate(request.full_url, payload['model'])
            row = dict(id=len(self.rows) + 1, set_id=context['set_id'], kind=context['kind'],
                       task=context['task'], endpoint=request.full_url, model=payload['model'],
                       request_digest=matching.digest(payload), state='intent', issued_at=now(),
                       response_at=None, elapsed_seconds=None, http_status=None, usage=None,
                       tokens=token_values(None), estimated_cost=None, supplier_bill=None,
                       cost_status='unknown', simulated=self.offline is not None)
            self.rows.append(row)
            self._flush_locked()  # Intent is durable BEFORE entering transport; a crash stays uncertain.
        started = time.perf_counter()
        transport_stage = 'open'
        response = None
        try:
            response = (self.offline.send(request, timeout, set_id=context['set_id'], kind=context['kind'])
                        if self.offline else original(request, timeout=timeout))
            row['http_status'] = getattr(response, 'status', None)
            transport_stage = 'read'
            with response:
                raw = response.read(1024 * 1024 + 1)
        except BaseException as exc:
            exception_code = getattr(exc, 'code', None)
            if type(exception_code) is not int:
                exception_code = None
            with self._lock:
                row.update(state='uncertain', response_at=now(), elapsed_seconds=time.perf_counter() - started,
                           http_status=(getattr(response, 'status', None) if response is not None else exception_code),
                           transport_stage=transport_stage,
                           exception_type=type(exc).__module__ + '.' + type(exc).__qualname__,
                           exception_code=exception_code, cost_status='unknown_transport_outcome')
                self.pause_reason = 'request_requires_reconciliation'
                self._flush_locked()
            raise
        with self._lock:
            row.update(state='response', response_at=now(), elapsed_seconds=time.perf_counter() - started)
            try:
                body = json.loads(raw) if len(raw) <= 1024 * 1024 else None
                usage = body.get('usage') if isinstance(body, dict) else None
                row.update(usage=usage, tokens=token_values(usage))
                row['estimated_cost'] = self.estimate(row)
                row['cost_status'] = 'estimated' if row['estimated_cost'] is not None else 'usage_or_pricing_unknown'
            except (ValueError, TypeError, KeyError):
                row['cost_status'] = 'invalid_response_usage_unknown'
            self._flush_locked()
        return BytesResponse(raw)

    @contextmanager
    def observe(self):
        original_http = matching.urlopen
        original_json = matching.request_json
        original_execute = sku_lifecycle.ModelWork.execute
        original_verify = matching.ImageJudge.verify
        ledger = self

        def request_json(config, content, instruction, usage=None, kind=''):
            old = ledger.kind
            ledger.kind = {'compare': 'judgment', 'recommend': 'recommendation'}.get(kind, kind)
            try:
                return original_json(config, content, instruction, usage=usage, kind=kind)
            finally:
                ledger.kind = old

        def execute(work, branch, context, members, rule, cache_key, call):
            old_set_id = ledger.set_id
            ledger.set_id = work.snapshot.get('id')
            old = ledger.task
            ledger.task = dict(branch=branch, key=matching.digest(dict(branch=branch, context=context)),
                               members=members, rule=rule)
            task_context = ledger.task
            try:
                result = original_execute(work, branch, context, members, rule, cache_key, call)
                if ledger.on_task:
                    ledger.on_task(work.snapshot)
                # Record that the production parser/task has handled these responses.
                with ledger._lock:
                    for row in ledger.rows:
                        if row['set_id'] == ledger.set_id and row.get('task', {}).get('key') == task_context['key']:
                            row['task_checkpointed'] = True
                            row['production_task_state'] = work.tasks[task_context['key']]['state']
                    ledger._flush_locked()
                return result
            finally:
                ledger.task = old
                ledger.set_id = old_set_id

        def verify(judge):
            # A recovery run may reuse a durable successful visual check; only the
            # missing production task should issue a new paid request.
            with ledger._lock:
                reused = any(row['set_id'] == ledger.set_id and row['kind'] == 'verify'
                             and row['state'] == 'response' and row.get('task_checkpointed')
                             for row in ledger.rows)
            if ledger.allow_reconciled_recovery and reused:
                judge._verified = True
                return
            return original_verify(judge)

        matching.urlopen = lambda request, timeout: ledger.send(original_http, request, timeout)
        matching.request_json = request_json
        sku_lifecycle.ModelWork.execute = execute
        matching.ImageJudge.verify = verify
        try:
            yield self
        finally:
            matching.urlopen = original_http
            matching.request_json = original_json
            sku_lifecycle.ModelWork.execute = original_execute
            matching.ImageJudge.verify = original_verify

    def summary(self, rows=None):
        with self._lock:
            rows = copy.deepcopy(self.rows if rows is None else rows)
        totals = {field: dict(known=sum(r['tokens'][field] or 0 for r in rows),
                              unknown_requests=sum(r['tokens'][field] is None for r in rows)) for field in TOKEN_FIELDS}
        return dict(http_calls=len(rows), http_elapsed_seconds=sum(r.get('elapsed_seconds') or 0 for r in rows), calls_by_kind=dict(Counter(r['kind'] for r in rows)), tokens=totals,
                    known_estimated_cost=str(sum((Decimal(r['estimated_cost']) for r in rows if r['estimated_cost'] is not None), Decimal(0))),
                    estimated_cost=(None if any(r['estimated_cost'] is None for r in rows) else
                                    str(sum((Decimal(r['estimated_cost']) for r in rows), Decimal(0)))),
                    supplier_bill=None if rows else '0', currency=self.pricing.get('currency') if self.pricing else None,
                    pricing_status='confirmed' if self.pricing else 'not_provided', pause_reason=self.pause_reason)


@contextmanager
def run_lock(output):
    """OS lock releases on process death; an old lock file is safe to retain."""
    path = output / 'run.lock'
    with path.open('a+b') as stream:
        stream.seek(0, 2)
        if stream.tell() == 0:
            stream.write(b'0')
            stream.flush()
        stream.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ValueError('run is locked by another process') from None
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == 'nt':
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream, fcntl.LOCK_UN)
