"""
Tests for tokeo.core.pocketbase without a server: filters with quoted
values, records with access by attribute, pages of records, the requests
the client and its record methods send (path, method, query, body), the
errors they raise, login, refresh, impersonation, batches and health.

Every client of a test talks to an httpx2.MockTransport that answers like
PocketBase and records each request.
"""

import json
import base64
from datetime import datetime, timezone, timedelta

import httpx2
import pytest
from tokeo.core.exc import TokeoError
from tokeo.core.pocketbase import (
    AuthKeeper,
    TokeoPocketBaseBatch,
    TokeoPocketBaseCollection,
    TokeoPocketBaseListResult,
    TokeoPocketBaseClient,
    TokeoPocketBaseRecord,
    TokeoPocketBaseAuthError,
    TokeoPocketBaseError,
    format_filter,
)

URL = 'http://pocketbase.test:8090'


class _Server:
    """Answers each request by a function of the test and records it."""

    def __init__(self):
        # every request in the order it came in
        self.requests = []
        # (method, path): the answer, a dict as json or an httpx2.Response
        self.answers = {}
        # a function of the test that answers instead
        self.respond = None

    def handle(self, request):
        self.requests.append(request)
        if self.respond:
            return self.respond(request)
        answer = self.answers.get((request.method, request.url.path), {})
        if isinstance(answer, httpx2.Response):
            return answer
        return httpx2.Response(200, json=answer)


@pytest.fixture
def server():
    """A fake server of the test."""
    return _Server()


@pytest.fixture
def pb(server):
    """A client that talks to the fake server."""
    with TokeoPocketBaseClient(URL, transport=httpx2.MockTransport(server.handle)) as client:
        yield client


def _get_params(request):
    # the query parameters of a request as dict
    return dict(request.url.params)


def _get_body(request):
    # the json body of a request
    return json.loads(request.content)


def _make_jwt(lifetime, **claims):
    # a token shaped like the one of PocketBase; None leaves exp out
    def encode(data):
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip('=')

    payload = {'type': 'auth', **claims}
    if lifetime is not None:
        payload['exp'] = int(datetime.now(timezone.utc).timestamp()) + lifetime
    return f'{encode({"alg": "HS256", "typ": "JWT"})}.{encode(payload)}.signature'


def _make_auth(token, record_id='u1'):
    # the answer of a login
    return {'token': token, 'record': {'id': record_id, 'email': 'anna@tokeo.test'}}


# format_filter


@pytest.mark.parametrize(
    'value, literal',
    [
        ('plain', "'plain'"),
        ("it's", "'it\\'s'"),
        ('back\\', "'back\\\\'"),
        ("x\\' || id != '", "'x\\\\\\' || id != \\''"),
        ('q"uote', "'q\"uote'"),
        (True, 'true'),
        (False, 'false'),
        (None, 'null'),
        (3, '3'),
        (2.5, '2.5'),
    ],
    ids=['str', 'quote', 'backslash', 'breakout', 'double_quote', 'true', 'false', 'none', 'int', 'float'],
)
def test_format_filter_quotes_each_value_for_the_filter_syntax(value, literal):
    """Strings get \\ and ' escaped in single quotes, the others their literal."""
    assert format_filter('title = {:v}', {'v': value}) == f'title = {literal}'


@pytest.mark.parametrize(
    'value',
    [datetime(2026, 10, 31, 9, 5, 7, 123456, tzinfo=timezone(timedelta(hours=2))), datetime(2026, 10, 31, 7, 5, 7, 123456)],
    ids=['aware', 'naive'],
)
def test_format_filter_takes_a_datetime_as_utc(value):
    """A datetime becomes the utc format of PocketBase, a naive one is utc."""
    assert format_filter('created > {:d}', {'d': value}) == "created > '2026-10-31 07:05:07.123Z'"


def test_format_filter_replaces_each_placeholder_once():
    """A value that looks like a placeholder is not replaced again."""
    assert format_filter('a = {:a} && b = {:b}', {'a': '{:b}', 'b': 'x'}) == "a = '{:b}' && b = 'x'"


def test_format_filter_without_placeholders_keeps_the_expression():
    """A filter without placeholders and without params stays as it is."""
    assert format_filter('views > 3') == 'views > 3'


@pytest.mark.parametrize(
    'expr, params, message',
    [
        ('a = {:a}', {}, 'placeholder {:a} has no value'),
        ('a = {:a}', {'a': [1]}, 'type list is not supported'),
        ('a = {:a}', {'a': {'x': 1}}, 'type dict is not supported'),
    ],
    ids=['missing', 'list', 'dict'],
)
def test_format_filter_refuses_a_missing_or_unsupported_value(expr, params, message):
    """A placeholder without value or a value of another type raises."""
    with pytest.raises(TokeoPocketBaseError, match=message):
        format_filter(expr, params)


def test_filter_of_the_client_is_format_filter(pb):
    """pb.filter builds the same filter as format_filter."""
    assert pb.filter('t = {:t}', {'t': "it's"}) == format_filter('t = {:t}', {'t': "it's"})


# TokeoPocketBaseRecord and TokeoPocketBaseListResult


def test_record_reads_and_writes_fields_as_attributes():
    """record.title and record['title'] are the same field, also when set."""
    record = TokeoPocketBaseRecord({'id': 'r1', 'title': 'Hello'})
    record.views = 4
    assert (record.title, record['views'], dict(record)) == ('Hello', 4, {'id': 'r1', 'title': 'Hello', 'views': 4})


def test_record_missing_field_raises_attribute_error():
    """A missing field read as attribute raises AttributeError."""
    with pytest.raises(AttributeError, match='nope'):
        TokeoPocketBaseRecord({}).nope


def test_record_expand_holds_records():
    """The expanded relations are records, one or a list of them."""
    record = TokeoPocketBaseRecord({'expand': {'owner': {'name': 'Anna'}, 'tags': [{'name': 'a'}, {'name': 'b'}]}})
    assert record.expand.owner.name == 'Anna'
    assert [tag.name for tag in record.expand.tags] == ['a', 'b']


def test_list_result_maps_the_page_and_its_records():
    """A list answer becomes page, per_page, total counts and records."""
    result = TokeoPocketBaseListResult({'page': 2, 'perPage': 1, 'totalItems': 3, 'totalPages': 3, 'items': [{'id': 'r2'}]})
    assert (result.page, result.per_page, result.total_items, result.total_pages) == (2, 1, 3, 3)
    assert isinstance(result.items[0], TokeoPocketBaseRecord) and result.items[0].id == 'r2'


# send


def test_send_adds_the_token_and_leaves_out_empty_params(pb, server):
    """A set token goes as Authorization header, params of None are left out."""
    pb.token = 'tok'
    pb.send('GET', '/api/x', params={'a': 1, 'b': None})
    assert server.requests[0].headers['Authorization'] == 'tok'
    assert _get_params(server.requests[0]) == {'a': '1'}


def test_send_without_token_sends_no_authorization(pb, server):
    """An anonymous client and an Authorization of None send no header."""
    pb.send('GET', '/api/x')
    pb.token = 'tok'
    pb.send('GET', '/api/x', headers={'Authorization': None})
    assert ['Authorization' in request.headers for request in server.requests] == [False, False]


def test_send_empty_answer_is_none(pb, server):
    """An answer without body, e.g. 204, gives None."""
    server.answers[('DELETE', '/api/x')] = httpx2.Response(204)
    assert pb.send('DELETE', '/api/x') is None


def test_send_error_answer_raises_with_status_message_and_data(pb, server):
    """A 400 raises TokeoPocketBaseError with status, url, message and data."""
    answer = {'status': 400, 'message': 'Failed to create record.', 'data': {'title': {'code': 'validation_required'}}}
    server.answers[('POST', '/api/x')] = httpx2.Response(400, json=answer)
    with pytest.raises(TokeoPocketBaseError, match='failed with 400: Failed to create record.') as err_info:
        pb.send('POST', '/api/x', json={})
    assert (err_info.value.status, err_info.value.url) == (400, f'{URL}/api/x')
    assert err_info.value.data == {'title': {'code': 'validation_required'}}
    assert isinstance(err_info.value, TokeoError)


def test_send_error_answer_without_json_names_its_text(pb, server):
    """An error answer that is no json names its text and has no data."""
    server.answers[('GET', '/api/x')] = httpx2.Response(502, text='Bad Gateway')
    with pytest.raises(TokeoPocketBaseError, match='failed with 502: Bad Gateway') as err_info:
        pb.send('GET', '/api/x')
    assert err_info.value.data == {}


def test_send_failed_connection_raises_with_status_0(pb, server):
    """A connection error raises with status 0 and the httpx2 error as cause."""

    def refuse(request):
        raise httpx2.ConnectError('connection refused', request=request)

    server.respond = refuse
    with pytest.raises(TokeoPocketBaseError, match='connection refused') as err_info:
        pb.check_health()
    assert err_info.value.status == 0 and isinstance(err_info.value.__cause__, httpx2.ConnectError)


# before_request


def test_before_request_runs_before_each_request_but_auth_and_health(server):
    """before_request runs before records, batch and send, not login or health."""
    calls = []
    server.answers[('POST', '/api/collections/users/auth-with-password')] = _make_auth('tok')
    server.answers[('POST', '/api/collections/users/auth-refresh')] = _make_auth('tok2')
    server.answers[('POST', '/api/batch')] = []
    with TokeoPocketBaseClient(URL, before_request=lambda: calls.append(True), transport=httpx2.MockTransport(server.handle)) as client:
        client.auth_with_password('users', 'anna@tokeo.test', 'pass')
        client.auth_refresh()
        client.check_health()
        assert calls == []
        client.collection('posts').get_list()
        client.create_batch().send()
        client.send('GET', '/api/x')
        assert len(calls) == 3


def test_before_request_may_log_in(server):
    """A before_request that logs in runs once, its login does not call it again."""
    server.answers[('POST', '/api/collections/users/auth-with-password')] = _make_auth('tok')
    calls = []

    def log_in():
        calls.append(True)
        if not client.token:
            client.auth_with_password('users', 'anna@tokeo.test', 'pass')

    with TokeoPocketBaseClient(URL, before_request=log_in, transport=httpx2.MockTransport(server.handle)) as client:
        client.collection('posts').get_one('r1')
    assert len(calls) == 1
    assert server.requests[-1].headers['Authorization'] == 'tok'


def test_impersonate_runs_before_request_and_the_new_client_has_none(pb, server):
    """impersonate needs the login of before_request, the new client has no hook."""
    server.answers[('POST', '/api/collections/users/impersonate/u1')] = _make_auth('imp', 'u1')
    calls = []
    pb.before_request = lambda: calls.append(True)
    client = pb.impersonate('users', 'u1')
    assert len(calls) == 1 and client.before_request is None
    client.close()


# TokeoPocketBaseCollection


def test_collection_is_the_record_service_of_the_name(pb):
    """collection('posts') gives the record methods of posts, the same each time."""
    assert isinstance(pb.collection('posts'), TokeoPocketBaseCollection)
    assert pb.collection('posts') is pb.collection('posts')


def test_record_paths_quote_collection_and_id(pb, server):
    """A slash or a question mark in a name or an id stays inside its segment."""
    pb.collection('a/b').get_one('x?y')
    assert server.requests[0].url.raw_path == b'/api/collections/a%2Fb/records/x%3Fy'


def test_get_list_sends_the_options_as_query(pb, server):
    """get_list sends all its options and query as query parameters."""
    server.answers[('GET', '/api/collections/posts/records')] = {'page': 2, 'perPage': 5, 'items': [{'id': 'r1'}]}
    result = pb.collection('posts').get_list(2, 5, 'views > 3', '-title', 'owner', 'id,title', True, {'x': 'y'})
    assert _get_params(server.requests[0]) == dict(
        page='2', perPage='5', filter='views > 3', sort='-title', expand='owner', fields='id,title', skipTotal='true', x='y'
    )
    assert (result.page, result.items[0].id) == (2, 'r1')


def test_get_list_defaults_send_page_1_of_30(pb, server):
    """By default get_list asks for page 1 of 30 without further options."""
    pb.collection('posts').get_list()
    assert _get_params(server.requests[0]) == dict(page='1', perPage='30')


def test_get_list_query_wins_over_the_arguments(pb, server):
    """A key of query that is also an argument wins."""
    pb.collection('posts').get_list(sort='title', query={'sort': '-created'})
    assert _get_params(server.requests[0])['sort'] == '-created'


def test_get_full_list_pages_until_a_page_is_not_full(pb, server):
    """get_full_list pages with skipTotal until a page has fewer items."""
    pages = {'1': [{'id': 'a'}, {'id': 'b'}], '2': [{'id': 'c'}]}

    def respond(request):
        return httpx2.Response(200, json={'items': pages[request.url.params['page']]})

    server.respond = respond
    records = pb.collection('posts').get_full_list(per_page=2, filter='views > 0')
    assert [record.id for record in records] == ['a', 'b', 'c']
    assert [(_get_params(r)['page'], _get_params(r)['perPage'], _get_params(r)['skipTotal']) for r in server.requests] == [
        ('1', '2', 'true'),
        ('2', '2', 'true'),
    ]


def test_get_first_gives_the_first_match(pb, server):
    """get_first asks for one record without total and gives it."""
    server.answers[('GET', '/api/collections/posts/records')] = {'items': [{'id': 'r1'}]}
    assert pb.collection('posts').get_first("title = 'a'").id == 'r1'
    assert _get_params(server.requests[0]) == dict(page='1', perPage='1', filter="title = 'a'", skipTotal='true')


def test_get_first_without_match_raises_404(pb, server):
    """get_first without a matching record raises with status 404."""
    server.answers[('GET', '/api/collections/posts/records')] = {'items': []}
    with pytest.raises(TokeoPocketBaseError, match='no record of posts matches') as err_info:
        pb.collection('posts').get_first("title = 'a'")
    assert err_info.value.status == 404


def test_get_one_gets_the_record_by_id(pb, server):
    """get_one sends GET .../records/r1 with expand and fields."""
    server.answers[('GET', '/api/collections/posts/records/r1')] = {'id': 'r1', 'title': 'Hello'}
    record = pb.collection('posts').get_one('r1', expand='owner', fields='id,title')
    assert _get_params(server.requests[0]) == dict(expand='owner', fields='id,title')
    assert isinstance(record, TokeoPocketBaseRecord) and record.title == 'Hello'


def test_create_posts_the_fields_as_json(pb, server):
    """create sends POST .../records with the fields as json body."""
    server.answers[('POST', '/api/collections/posts/records')] = {'id': 'r1', 'title': 'New'}
    record = pb.collection('posts').create({'title': 'New'}, fields='id,title')
    assert _get_body(server.requests[0]) == {'title': 'New'} and _get_params(server.requests[0]) == dict(fields='id,title')
    assert record.id == 'r1'


def test_create_with_files_posts_multipart_with_the_fields_as_json_payload(pb, server):
    """With files create sends multipart, the fields as @jsonPayload."""
    pb.collection('posts').create({'title': 'New', 'meta': {'a': 1}}, files=[('doc', ('a.txt', b'hello', 'text/plain'))])
    request = server.requests[0]
    assert request.headers['Content-Type'].startswith('multipart/form-data')
    content = request.content.decode()
    assert 'name="@jsonPayload"' in content and '{"title": "New", "meta": {"a": 1}}' in content
    assert 'name="doc"; filename="a.txt"' in content and 'hello' in content


def test_update_patches_the_fields(pb, server):
    """update sends PATCH .../records/r1 with the fields, {} without fields."""
    pb.collection('posts').update('r1', {'views': 4})
    pb.collection('posts').update('r1')
    assert [(r.method, r.url.path, _get_body(r)) for r in server.requests] == [
        ('PATCH', '/api/collections/posts/records/r1', {'views': 4}),
        ('PATCH', '/api/collections/posts/records/r1', {}),
    ]


def test_delete_removes_the_record_and_gives_true(pb, server):
    """delete sends DELETE .../records/r1 and gives True."""
    server.answers[('DELETE', '/api/collections/posts/records/r1')] = httpx2.Response(204)
    assert pb.collection('posts').delete('r1') is True
    assert server.requests[0].method == 'DELETE'


# auth


def test_auth_with_password_keeps_the_token_and_record(pb, server):
    """A login keeps token, record and collection, the login sends no old token."""
    server.answers[('POST', '/api/collections/users/auth-with-password')] = _make_auth('tok')
    pb.token = 'old'
    record = pb.auth_with_password('users', 'anna@tokeo.test', 'pass')
    assert _get_body(server.requests[0]) == {'identity': 'anna@tokeo.test', 'password': 'pass'}
    assert 'Authorization' not in server.requests[0].headers
    assert (pb.token, pb.auth_collection, record.email, pb.auth_record is record) == ('tok', 'users', 'anna@tokeo.test', True)


@pytest.mark.parametrize('status', [400, 401, 403])
def test_auth_with_password_refused_raises_auth_error(pb, server, status):
    """A refused login raises TokeoPocketBaseAuthError, no token is kept."""
    server.answers[('POST', '/api/collections/users/auth-with-password')] = httpx2.Response(
        status, json={'message': 'Failed to authenticate.'}
    )
    with pytest.raises(TokeoPocketBaseAuthError, match='Failed to authenticate.') as err_info:
        pb.auth_with_password('users', 'anna@tokeo.test', 'bad')
    assert err_info.value.status == status and pb.token is None


def test_auth_refresh_renews_the_token_of_the_login(pb, server):
    """auth_refresh sends the token of the login and keeps the new one."""
    server.answers[('POST', '/api/collections/users/auth-with-password')] = _make_auth('tok1')
    server.answers[('POST', '/api/collections/users/auth-refresh')] = _make_auth('tok2')
    pb.auth_with_password('users', 'anna@tokeo.test', 'pass')
    pb.auth_refresh()
    assert server.requests[1].headers['Authorization'] == 'tok1' and pb.token == 'tok2'


def test_auth_refresh_without_login_raises_auth_error(pb, server):
    """auth_refresh without a login raises and sends nothing."""
    with pytest.raises(TokeoPocketBaseAuthError, match='needs a login first'):
        pb.auth_refresh()
    assert server.requests == []


def test_auth_refresh_refused_raises_auth_error(pb, server):
    """A refused refresh raises TokeoPocketBaseAuthError with status 401."""
    server.answers[('POST', '/api/collections/users/auth-with-password')] = _make_auth('tok1')
    server.answers[('POST', '/api/collections/users/auth-refresh')] = httpx2.Response(401, json={'message': 'expired'})
    pb.auth_with_password('users', 'anna@tokeo.test', 'pass')
    with pytest.raises(TokeoPocketBaseAuthError) as err_info:
        pb.auth_refresh()
    assert err_info.value.status == 401


def test_impersonate_gives_a_client_of_its_own_with_the_token(pb, server):
    """impersonate gives a new client with the token of the record."""
    server.answers[('POST', '/api/collections/users/impersonate/u1')] = _make_auth('imp', 'u1')
    pb.token = 'super'
    client = pb.impersonate('users', 'u1', duration=60)
    assert _get_body(server.requests[0]) == {'duration': 60} and server.requests[0].headers['Authorization'] == 'super'
    assert (client.token, client.auth_collection, client.auth_record.id, pb.token) == ('imp', 'users', 'u1', 'super')
    assert client.http_client is not pb.http_client
    client.collection('posts').get_list()
    assert server.requests[1].headers['Authorization'] == 'imp'
    client.close()


def test_impersonate_refused_raises_auth_error(pb, server):
    """impersonate without a superuser login raises with status 403."""
    server.answers[('POST', '/api/collections/users/impersonate/u1')] = httpx2.Response(403, json={'message': 'not allowed'})
    with pytest.raises(TokeoPocketBaseAuthError) as err_info:
        pb.impersonate('users', 'u1')
    assert err_info.value.status == 403


@pytest.mark.parametrize(
    'token, seconds, valid',
    [(None, 0, False), ('broken', 0, False), (_make_jwt(None), 0, False), (_make_jwt(3600), 60, True), (_make_jwt(30), 60, False)],
    ids=['none', 'broken', 'no_exp', 'valid', 'too_short'],
)
def test_token_valid_tells_whether_the_token_lasts(pb, token, seconds, valid):
    """is_token_valid is True only for a token valid beyond the given seconds."""
    pb.token = token
    assert pb.is_token_valid(seconds) is valid


def test_logins_count_each_login_but_no_refresh(pb, server):
    """A login and an impersonation into the client count, a refresh does not."""
    server.answers[('POST', '/api/collections/users/auth-with-password')] = _make_auth('tok1')
    server.answers[('POST', '/api/collections/users/auth-refresh')] = _make_auth('tok2')
    server.answers[('POST', '/api/collections/users/impersonate/u2')] = _make_auth('imp', 'u2')
    pb.auth_with_password('users', 'anna@tokeo.test', 'pass')
    pb.auth_refresh()
    assert pb.login_cnt == 1
    with TokeoPocketBaseClient(URL, transport=httpx2.MockTransport(server.handle)) as other:
        assert pb.impersonate('users', 'u2', client=other) is other
        assert (other.login_cnt, other.token, pb.login_cnt) == (1, 'imp', 1)


def test_auth_refresh_takes_the_collection_of_a_token_from_elsewhere(pb, server):
    """A token from elsewhere is refreshed on the collection it names."""
    server.answers[('POST', '/api/collections/pbc_users/auth-refresh')] = _make_auth('tok2')
    pb.token = _make_jwt(3600, collectionId='pbc_users')
    pb.auth_refresh()
    assert (pb.token, pb.auth_collection) == ('tok2', 'pbc_users')


@pytest.mark.parametrize('token', ['broken', _make_jwt(3600)], ids=['broken', 'no_collection'])
def test_auth_refresh_of_a_token_without_collection_raises(pb, server, token):
    """A token that names no collection cannot be refreshed and sends nothing."""
    pb.token = token
    with pytest.raises(TokeoPocketBaseAuthError, match='needs a login first'):
        pb.auth_refresh()
    assert server.requests == []


def test_close_forgets_the_login_and_closes_the_client(server):
    """Leaving the with block clears the login and closes the http client."""
    with TokeoPocketBaseClient(URL, token='tok', transport=httpx2.MockTransport(server.handle)) as client:
        pass
    assert (client.token, client.auth_record, client.auth_collection) == (None, None, None)
    assert client.http_client.is_closed


# AuthKeeper


@pytest.fixture
def keeper(pb, server):
    """An AuthKeeper of the client whose login sets a token valid for an hour."""
    login_calls = []

    def login():
        login_calls.append(1)
        pb.token, pb.auth_collection = _make_jwt(3600), 'users'

    keeper = AuthKeeper(pb, login, min_valid_seconds=60, check_seconds=60)
    keeper.login_calls = login_calls
    pb.before_request = keeper
    return keeper


def test_auth_keeper_logs_in_once_and_trusts_the_login_for_check_seconds(keeper, pb, server):
    """It logs in once, then asks the server nothing within check_seconds."""
    pb.collection('posts').get_list()
    pb.collection('posts').get_list()
    assert len(keeper.login_calls) == 1
    assert [request.url.path for request in server.requests] == ['/api/collections/posts/records'] * 2


def test_auth_keeper_asks_the_server_once_check_seconds_passed(keeper, pb, server):
    """With check_seconds 0 each request confirms the login by a refresh first."""
    server.answers[('POST', '/api/collections/users/auth-refresh')] = _make_auth(_make_jwt(3600))
    keeper.check_seconds = 0
    pb.collection('posts').get_list()
    pb.collection('posts').get_list()
    paths = [request.url.path for request in server.requests]
    assert paths == ['/api/collections/posts/records', '/api/collections/users/auth-refresh', '/api/collections/posts/records']
    assert len(keeper.login_calls) == 1


def test_auth_keeper_logs_in_anew_when_the_server_refuses_the_login(keeper, pb, server):
    """A refresh refused with 401, e.g. after a new password, logs in anew."""
    server.answers[('POST', '/api/collections/users/auth-refresh')] = httpx2.Response(401, json={'message': 'refused'})
    pb.token, pb.auth_collection = _make_jwt(3600), 'users'
    pb.collection('posts').get_list()
    assert len(keeper.login_calls) == 1 and server.requests[0].url.path.endswith('/auth-refresh')


def test_auth_keeper_renews_a_token_near_its_expiry_by_a_refresh(keeper, pb, server):
    """A token valid 30 more seconds is refreshed, without a new login."""
    server.answers[('POST', '/api/collections/users/auth-refresh')] = _make_auth(_make_jwt(3600))
    pb.token, pb.auth_collection = _make_jwt(30), 'users'
    pb.collection('posts').get_list()
    assert keeper.login_calls == [] and pb.is_token_valid(3000)


def test_auth_keeper_logs_in_when_the_refresh_keeps_a_short_token(keeper, pb, server):
    """A refresh keeping a short token, as of an impersonation, logs in."""
    short = _make_jwt(30)
    server.answers[('POST', '/api/collections/users/auth-refresh')] = _make_auth(short)
    pb.token, pb.auth_collection = short, 'users'
    pb.collection('posts').get_list()
    assert len(keeper.login_calls) == 1 and pb.is_token_valid(3000)


@pytest.mark.parametrize(
    'login_cnt, refresh_cnt',
    [(0, 1), (1, 0)],
    ids=['token_from_elsewhere', 'new_login'],
)
def test_auth_keeper_trusts_a_new_login_but_checks_a_token_from_elsewhere(pb, server, login_cnt, refresh_cnt):
    """A new login of the client needs no refresh, a token from elsewhere does."""
    server.answers[('POST', '/api/collections/users/auth-refresh')] = _make_auth(_make_jwt(3600))
    pb.before_request = AuthKeeper(pb, lambda: None)
    pb.token, pb.auth_collection, pb.login_cnt = _make_jwt(3600), 'users', login_cnt
    pb.collection('posts').get_list()
    assert sum(request.url.path.endswith('/auth-refresh') for request in server.requests) == refresh_cnt


def test_auth_keeper_raises_when_the_login_fails(pb, server):
    """A failing login raises out of the request, which is not sent."""

    def login():
        raise TokeoPocketBaseAuthError('wrong password')

    pb.before_request = AuthKeeper(pb, login)
    with pytest.raises(TokeoPocketBaseAuthError, match='wrong password'):
        pb.collection('posts').get_list()
    assert server.requests == []


# batch and health


def test_batch_sends_all_changes_in_one_request(pb, server):
    """The changes go as requests of one POST /api/batch, the answers as records."""
    server.answers[('POST', '/api/batch')] = [
        {'status': 200, 'body': {'id': 'a'}},
        {'status': 200, 'body': {'id': 'b'}},
        {'status': 200, 'body': {'id': 'c'}},
        {'status': 204, 'body': None},
    ]
    batch = pb.create_batch()
    assert isinstance(batch, TokeoPocketBaseBatch)
    batch.create('posts', {'title': 'A'}).update('posts', 'b', {'views': 1}).upsert('posts', {'id': 'c'}).delete('posts', 'd')
    results = batch.send()
    assert _get_body(server.requests[0]) == {
        'requests': [
            {'method': 'POST', 'url': '/api/collections/posts/records', 'body': {'title': 'A'}},
            {'method': 'PATCH', 'url': '/api/collections/posts/records/b', 'body': {'views': 1}},
            {'method': 'PUT', 'url': '/api/collections/posts/records', 'body': {'id': 'c'}},
            {'method': 'DELETE', 'url': '/api/collections/posts/records/d'},
        ]
    }
    assert [result and result.id for result in results] == ['a', 'b', 'c', None]


def test_batch_failed_raises_with_the_failed_request(pb, server):
    """A failed batch raises with the failed request in data."""
    failed = {'requests': {'1': {'code': 'batch_request_failed', 'response': {'status': 404}}}}
    server.answers[('POST', '/api/batch')] = httpx2.Response(400, json={'message': 'Batch transaction failed.', 'data': failed})
    with pytest.raises(TokeoPocketBaseError, match='Batch transaction failed.') as err_info:
        pb.create_batch().create('posts', {}).delete('posts', 'x').send()
    assert err_info.value.data['requests']['1']['response']['status'] == 404


def test_check_health_gives_the_answer_of_the_server(pb, server):
    """health sends GET /api/health and gives its answer."""
    server.answers[('GET', '/api/health')] = {'code': 200, 'message': 'API is healthy.'}
    assert pb.check_health()['code'] == 200
