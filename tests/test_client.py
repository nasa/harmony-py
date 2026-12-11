from concurrent.futures import Future, ThreadPoolExecutor
import copy
import datetime as dt
import io
import json
import os
import re
import threading
import time
from typing import List
import urllib.parse
import pathlib

import dateutil.parser
import pytest
import requests
import responses
from responses import registries

from urllib3.util.retry import Retry
from harmony.request import (
    BBox,
    WKT,
    Radius,
    Collection,
    LinkType,
    Request,
    Dimension,
    CapabilitiesRequest,
    AddLabelsRequest,
    DeleteLabelsRequest,
    JobsRequest,
    StepsRequest,
    WKT,
)
from harmony.client import (
    BatchSubmissionException,
    Client,
    ProcessingFailedException,
    DEFAULT_JOB_LABEL,
)
from harmony.config import Environment


@pytest.fixture()
def examples_dir():
    return pathlib.Path(__file__).parent.parent.joinpath('examples').absolute()


def expected_submit_url(collection_id, variables='all'):
    return (
        f'https://harmony.earthdata.nasa.gov/{collection_id}'
        f'/ogc-api-coverages/1.0.0/collections/parameter_vars/coverage/rangeset'
    )


def expected_status_url(job_id, link_type: LinkType = LinkType.https):
    return f'https://harmony.earthdata.nasa.gov/jobs/{job_id}?linktype={link_type.value}'


def expected_job_status_batch_url():
    return 'https://harmony.earthdata.nasa.gov/jobs/status'


def expected_pause_url(job_id, link_type: LinkType = LinkType.https):
    return f'https://harmony.earthdata.nasa.gov/jobs/{job_id}/pause?linktype={link_type.value}'


def expected_resume_url(job_id, link_type: LinkType = LinkType.https):
    return f'https://harmony.earthdata.nasa.gov/jobs/{job_id}/resume?linktype={link_type.value}'


def expected_cancel_url(job_id):
    return f'https://harmony.earthdata.nasa.gov/jobs/{job_id}/cancel'


def expected_steps_url(job_id):
    return f'https://harmony.earthdata.nasa.gov/jobs/{job_id}/steps'


def parse_multipart_data(request):
    """Parses multipart/form-data request to extract fields as strings."""
    body_bytes = request.body
    content_type = request.headers['Content-Type']

    # Extract boundary from Content-Type header
    boundary = content_type.split('boundary=')[1]
    boundary_bytes = ('--' + boundary).encode()

    parts = body_bytes.split(boundary_bytes)

    form_data = {}
    cd_regex = re.compile(
        rb'Content-Disposition: form-data; name="([^"]+)"(?:; filename="([^"]+)")?', re.IGNORECASE
    )

    for part in parts:
        if part.strip():
            # Splitting headers and body
            parts_split = part.split(b'\r\n\r\n', 1)
            if len(parts_split) == 2:
                headers, body = parts_split
                body = body.strip(b'\r\n')

                cd_match = cd_regex.search(headers)
                if cd_match:
                    field_name = cd_match.group(1).decode('utf-8')
                    filename = cd_match.group(2)

                    if filename:
                        filename = filename.decode('utf-8')
                        form_data[field_name] = {'filename': filename, 'content': body}
                    else:  # It's a regular form field
                        value = body.decode('utf-8').strip()
                        if field_name in form_data:
                            # If it's already a list, append to it
                            if isinstance(form_data[field_name], list):
                                form_data[field_name].append(value)
                            else:
                                # If it's not a list, make it a list with the old and new value
                                form_data[field_name] = [form_data[field_name], value]
                        else:
                            # If the field doesn't exist, add it normally
                            form_data[field_name] = value

    return form_data


def construct_expected_params(query_string):
    """Returns the expected parameters from a query string. Needed a custom function to
    handle multiple values for the same parameter name such as `subset`.
    """
    parsed_params = urllib.parse.parse_qsl(query_string)
    expected_params = {}
    for key, value in parsed_params:
        if key in expected_params:
            # If the key already exists, and it's not a list, convert it to a list
            if not isinstance(expected_params[key], list):
                expected_params[key] = [expected_params[key]]
            # Append the new value to the existing list
            expected_params[key].append(value)
        else:
            # Add the key-value pair to the dictionary
            expected_params[key] = value
    if os.getenv('EXCLUDE_DEFAULT_LABEL') != 'true':
        expected_params['label'] = DEFAULT_JOB_LABEL
    return expected_params


def is_expected_url_and_form_encoded_body(harmony_request, http_request):
    """Returns True if the URL and form encoded body match what is expected based
    on the harmony request object.
    """
    form_data_params = parse_multipart_data(http_request)
    async_params = ['forceAsync=true']

    spatial_params = []
    if harmony_request.spatial:
        w, s, e, n = harmony_request.spatial
        spatial_params = [f'subset=lat({s}:{n})', f'subset=lon({w}:{e})']

    temporal_params = []
    if harmony_request.temporal:
        start = harmony_request.temporal['start']
        stop = harmony_request.temporal['stop']
        temporal_params = [f'subset=time("{start.isoformat()}":"{stop.isoformat()}")']

    dimension_params = []
    if harmony_request.dimensions:
        for dim in harmony_request.dimensions:
            name = dim.name
            min = dim.min if dim.min is not None else '*'
            max = dim.max if dim.max is not None else '*'
            dimension_params += [f'subset={name}({min}:{max})']

    variable_params = ['variable=all']

    query_params = '&'.join(
        async_params + spatial_params + temporal_params + dimension_params + variable_params
    )
    if harmony_request.format is not None:
        query_params += f'&format{harmony_request.format}'
    if harmony_request.skip_preview is not None:
        query_params += f'&skipPreview={str(harmony_request.skip_preview).lower()}'

    expected_params = construct_expected_params(query_params)

    return form_data_params == expected_params and http_request.url == expected_submit_url(
        harmony_request.collection.id
    )


def expected_capabilities_url(request_params: dict):
    collection_id = request_params.get('collection_id')
    short_name = request_params.get('short_name')
    capabilities_version = request_params.get('capabilities_version')
    url = 'https://harmony.earthdata.nasa.gov/capabilities'
    if collection_id:
        url = f'{url}?collectionid={collection_id}'
    elif short_name:
        url = f'{url}?shortname={short_name}'

    if capabilities_version:
        url = f'{url}&version={capabilities_version}'

    return url


def fake_data_url(link_type: LinkType = LinkType.https):
    if link_type == LinkType.s3:
        fake_data_url = f'{link_type.value}://fakebucket/public/harmony/foo'
    else:
        fake_data_url = f'{link_type.value}://harmony.earthdata.nasa.gov/service-results'
    return f'{fake_data_url}/fake.tif'


def expected_user_agent_header_regex():
    # Since it's kinda overkill to find the exact character set
    #   allowed in platform/implementation/version/etc,
    #   the following regex may be a little bit more tolerant
    return r'\s*([^/\s]+/[^/\s]+)(\s+[^/\s]+/[^/\s]+)*\s*'


def expected_job(collection_id, job_id, link_type: LinkType = LinkType.https, extra_links=[]):
    return {
        'username': 'rfeynman',
        'status': 'running',
        'message': 'The job is being processed',
        'progress': 0,
        'createdAt': '2021-02-19T18:47:31.291Z',
        'updatedAt': '2021-02-19T18:47:31.291Z',
        'dataExpiration': '2021-03-21T18:47:31.291Z',
        'links': [
            {
                'title': 'Job Status',
                'href': f'https://harmony.earthdata.nasa.gov/jobs/{job_id}',
                'rel': 'self',
                'type': 'application/json',
            },
            {
                'title': 'STAC catalog',
                'href': f'https://harmony.earthdata.nasa.gov/stac/{job_id}/',
                'rel': 'stac-catalog-json',
                'type': 'application/json',
            },
            {
                'href': fake_data_url(link_type),
                'title': '2020_01_15_fake.nc.tif',
                'type': 'image/tiff',
                'rel': 'data',
                'bbox': [-179.95, -89.95, 179.95, 89.95],
                'temporal': {
                    'start': '2020-01-15T00:00:00.000Z',
                    'end': '2020-01-15T23:59:59.000Z',
                },
            },
            *extra_links,
        ],
        'request': (
            'https://harmony.earthdata.nasa.gov/{collection_id}/ogc-api-coverages/1.0.0'
            '/collections/parameter_vars/coverage/rangeset'
            '?forceAsync=True'
            '&subset=lat(52%3A77)'
            '&subset=lon(-165%3A-140)'
            '&subset=time(%222010-01-01T00%3A00%3A00%22%3A%222020-12-30T00%3A00%3A00%22)'
            '&variable=all'
        ),
        'numInputGranules': 32,
        'jobID': f'{job_id}',
    }


def expected_paused_job(
    collection_id, job_id, link_type: LinkType = LinkType.https, extra_links=[]
):
    job = expected_job(collection_id, job_id, link_type, extra_links)
    job['status'] = 'paused'
    job['progress'] = 10
    return job


def expected_capabilities(collection_id):
    return {
        'conceptId': 'C1940468263-POCLOUD',
        'shortName': 'SMAP_RSS_L3_SSS_SMI_8DAY-RUNNINGMEAN_V4',
        'variableSubset': False,
        'bboxSubset': False,
        'shapeSubset': False,
        'concatenate': True,
        'reproject': False,
        'outputFormats': ['application/x-zarr'],
        'services': [
            {
                'name': 'harmony/netcdf-to-zarr',
                'href': 'https://cmr.earthdata.nasa.gov/search/concepts/S2009180097-POCLOUD',
                'capabilities': {
                    'concatenation': True,
                    'concatenate_by_default': False,
                    'subsetting': {'variable': False},
                    'output_formats': ['application/x-zarr'],
                },
            }
        ],
        'variables': [
            {
                'name': 'fland',
                'href': 'https://cmr.earthdata.nasa.gov/search/concepts/V2093907988-POCLOUD',
            },
            {
                'name': 'time',
                'href': 'https://cmr.earthdata.nasa.gov/search/concepts/V2112018545-POCLOUD',
            },
        ],
        'capabilitiesVersion': '2',
    }


@responses.activate
def test_when_multiple_submits_it_only_authenticates_once():
    collection = Collection(id='C1940468263-POCLOUD')
    request = Request(collection=collection, spatial=BBox(-107, 40, -105, 42))
    job_id = '3141592653-abcd-1234'
    auth_url = 'https://harmony.earthdata.nasa.gov/jobs'
    responses.add(responses.GET, auth_url, status=200)
    responses.add(
        responses.POST,
        expected_submit_url(collection.id),
        status=200,
        json=expected_job(collection.id, job_id),
    )

    client = Client()
    client.submit(request)
    client.submit(request)

    assert len(responses.calls) == 3
    assert responses.calls[0].request.url == auth_url
    assert urllib.parse.unquote(responses.calls[0].request.url) == auth_url
    assert is_expected_url_and_form_encoded_body(request, responses.calls[1].request)
    assert is_expected_url_and_form_encoded_body(request, responses.calls[2].request)


@responses.activate
def test_with_bounding_box():
    collection = Collection(id='C1940468263-POCLOUD')
    request = Request(collection=collection, spatial=BBox(-107, 40, -105, 42))
    job_id = '21469294-d6f7-42cc-89f2-c81990a5d7f4'
    responses.add(
        responses.POST,
        expected_submit_url(collection.id),
        status=200,
        json=expected_job(collection.id, job_id),
    )

    actual_job_id = Client(should_validate_auth=False).submit(request)

    assert len(responses.calls) == 1
    assert responses.calls[0].request is not None
    assert is_expected_url_and_form_encoded_body(request, responses.calls[0].request)
    assert actual_job_id == job_id


@responses.activate
def test_with_single_dimension():
    collection = Collection(id='C1940468263-POCLOUD')
    request = Request(collection=collection, dimensions=[Dimension('foo', 0, 20.5)])
    job_id = '21469294-d6f7-42cc-89f2-c81990a5d7f4'
    responses.add(
        responses.POST,
        expected_submit_url(collection.id),
        status=200,
        json=expected_job(collection.id, job_id),
    )

    actual_job_id = Client(should_validate_auth=False).submit(request)

    assert len(responses.calls) == 1
    assert responses.calls[0].request is not None
    assert is_expected_url_and_form_encoded_body(request, responses.calls[0].request)
    assert actual_job_id == job_id


@responses.activate
def test_with_multiple_dimensions():
    collection = Collection(id='C1940468263-POCLOUD')
    request = Request(
        collection=collection,
        dimensions=[
            Dimension('foo', None, 20.5),
            Dimension(name='bar', max=20.1, min=-10.2),
            Dimension('baz'),
            Dimension('alpha', -10),
            Dimension('bravo', max=30),
            Dimension('charlie', min=20),
            Dimension('delta', 0, 20.5),
        ],
    )
    job_id = '21469294-d6f7-42cc-89f2-c81990a5d7f4'
    responses.add(
        responses.POST,
        expected_submit_url(collection.id),
        status=200,
        json=expected_job(collection.id, job_id),
    )

    actual_job_id = Client(should_validate_auth=False).submit(request)

    assert len(responses.calls) == 1
    assert responses.calls[0].request is not None
    assert is_expected_url_and_form_encoded_body(request, responses.calls[0].request)
    assert actual_job_id == job_id


@responses.activate
def test_with_temporal_range():
    collection = Collection(id='C1234-TATOOINE')
    request = Request(
        collection=collection,
        temporal={'start': dt.datetime(2010, 12, 1), 'stop': dt.datetime(2010, 12, 31)},
    )
    job_id = '1234abcd-deed-9876-c001-f00dbad'
    responses.add(
        responses.POST,
        expected_submit_url(collection.id),
        status=200,
        json=expected_job(collection.id, job_id),
    )

    actual_job_id = Client(should_validate_auth=False).submit(request)

    assert len(responses.calls) == 1
    assert responses.calls[0].request is not None
    assert is_expected_url_and_form_encoded_body(request, responses.calls[0].request)
    assert actual_job_id == job_id


@responses.activate
def test_with_bounding_box_and_temporal_range():
    collection = Collection(id='C333666999-EOSDIS')
    request = Request(
        collection=collection,
        spatial=BBox(-107, 40, -105, 42),
        temporal={'start': dt.datetime(2001, 1, 1), 'stop': dt.datetime(2003, 3, 31)},
    )
    job_id = '1234abcd-1234-9876-6666-999999abcd'
    responses.add(
        responses.POST,
        expected_submit_url(collection.id),
        status=200,
        json=expected_job(collection.id, job_id),
    )

    actual_job_id = Client(should_validate_auth=False).submit(request)

    assert len(responses.calls) == 1
    assert responses.calls[0].request is not None
    assert is_expected_url_and_form_encoded_body(request, responses.calls[0].request)
    assert actual_job_id == job_id


@responses.activate
def test_with_shapefile(examples_dir):
    collection = Collection(id='C333666999-EOSDIS')
    request = Request(
        collection=collection,
        shape=os.path.join(examples_dir, 'asf_example.json'),
        spatial=BBox(-107, 40, -105, 42),
    )
    job_id = '1234abcd-1234-9876-6666-999999abcd'
    responses.add(
        responses.POST,
        expected_submit_url(collection.id),
        status=200,
        json=expected_job(collection.id, job_id),
    )

    actual_job_id = Client(should_validate_auth=False).submit(request)

    assert len(responses.calls) == 1

    post_request = responses.calls[0].request
    post_body = post_request.body.decode('utf-8')

    assert post_request is not None

    # GeoJSON is present in the submit body
    assert 'FeatureCollection' in post_body
    assert 'Content-Type: application/geo+json' in post_body

    # Submit URL has no query params
    assert urllib.parse.unquote(post_request.url) == expected_submit_url(collection.id)

    # Would-be query params are in the POST body
    assert 'Content-Disposition: form-data; name="forceAsync"\r\n\r\ntrue' in post_body
    assert 'Content-Disposition: form-data; name="subset"\r\n\r\nlat(40:42)' in post_body
    assert 'Content-Disposition: form-data; name="subset"\r\n\r\nlon(-107:-105)' in post_body

    assert actual_job_id == job_id


def expected_edr_submit_url(collection_id, route):
    return (
        f'https://harmony.earthdata.nasa.gov/ogc-api-edr/1.1.0/collections/{collection_id}/{route}'
    )


@responses.activate
def test_with_radius():
    collection = Collection(id='C1234088182-EEDTEST')
    request = Request(
        collection=collection,
        spatial=Radius('POINT(-150 62)', 500, 'km'),
        temporal={'start': dt.datetime(2020, 1, 1), 'stop': dt.datetime(2020, 1, 31)},
        format='image/tiff',
    )
    job_id = '21469294-d6f7-42cc-89f2-c81990a5d7f4'
    responses.add(
        responses.POST,
        expected_edr_submit_url(collection.id, 'radius'),
        status=200,
        json=expected_job(collection.id, job_id),
    )

    actual_job_id = Client(should_validate_auth=False).submit(request)

    assert len(responses.calls) == 1
    post_request = responses.calls[0].request
    assert post_request.url == expected_edr_submit_url(collection.id, 'radius')
    assert post_request.headers['Content-Type'] == 'application/json'
    body = json.loads(post_request.body)
    assert body['coords'] == 'POINT(-150 62)'
    assert body['within'] == 500
    assert body['within-units'] == 'km'
    assert body['datetime'] == '2020-01-01T00:00:00Z/2020-01-31T00:00:00Z'
    assert body['f'] == 'image/tiff'
    assert body['parameter-name'] == ['all']
    assert body['forceAsync'] == 'true'
    assert actual_job_id == job_id


@responses.activate
def test_with_radius_around_multipoint():
    collection = Collection(id='C1234088182-EEDTEST')
    request = Request(
        collection=collection,
        spatial=Radius('MULTIPOINT((-150 62),(-147.7 64.8))', within=10.5, within_units='mi'),
    )
    job_id = '21469294-d6f7-42cc-89f2-c81990a5d7f4'
    responses.add(
        responses.POST,
        expected_edr_submit_url(collection.id, 'radius'),
        status=200,
        json=expected_job(collection.id, job_id),
    )

    Client(should_validate_auth=False).submit(request)

    body = json.loads(responses.calls[0].request.body)
    assert body['coords'] == 'MULTIPOINT((-150 62),(-147.7 64.8))'
    assert body['within'] == 10.5
    assert body['within-units'] == 'mi'


@pytest.mark.parametrize(
    'spatial, route',
    [
        (WKT('POINT(-150 62)'), 'position'),
        (WKT('POLYGON((30 10, 40 40, 20 40, 10 20, 30 10))'), 'area'),
        (WKT('LINESTRING(30 10, 10 30, 40 40)'), 'trajectory'),
        (Radius('POINT(-150 62)', 500), 'radius'),
    ],
)
def test_edr_submit_url(spatial, route):
    collection = Collection(id='C1234088182-EEDTEST')
    request = Request(collection=collection, spatial=spatial)

    url = Client(should_validate_auth=False)._submit_url(request)

    assert url == expected_edr_submit_url(collection.id, route)


def test_request_as_url_with_radius():
    collection = Collection(id='C1234088182-EEDTEST')
    request = Request(collection=collection, spatial=Radius('POINT(-150 62)', 500, 'km'))

    url = Client(should_validate_auth=False).request_as_url(request)
    parsed = urllib.parse.urlparse(url)
    query = urllib.parse.parse_qs(parsed.query)

    assert f'{parsed.scheme}://{parsed.netloc}{parsed.path}' == expected_edr_submit_url(
        collection.id, 'radius'
    )
    assert query['coords'] == ['POINT(-150 62)']
    assert query['within'] == ['500']
    assert query['within-units'] == ['km']


def test_with_invalid_radius_request():
    collection = Collection(id='C1234088182-EEDTEST')
    request = Request(collection=collection, spatial=Radius('POINT(-150 62)', -1))

    with pytest.raises(Exception, match='Radius within must be a positive number'):
        Client(should_validate_auth=False).submit(request)


def test_with_invalid_request():
    collection = Collection(id='C333666999-EOSDIS')
    request = Request(collection=collection, spatial=BBox(-190, -100, 100, 190))

    with pytest.raises(Exception):
        Client(should_validate_auth=False).submit(request)


@responses.activate
def test_get_request_has_user_agent_headers():
    collection = Collection('foobar')
    request = Request(
        collection=collection,
    )
    responses.add(
        responses.POST,
        expected_submit_url(collection.id),
        status=200,
        json=expected_job(collection.id, 'abcd-1234'),
    )

    Client(should_validate_auth=False).submit(request)

    assert len(responses.calls) == 1
    assert responses.calls[0].request is not None
    assert responses.calls[0].request.headers is not None
    headers = responses.calls[0].request.headers
    assert 'User-Agent' in headers
    user_agent_header = headers['User-Agent']
    assert re.match(expected_user_agent_header_regex(), user_agent_header)


@responses.activate
def test_post_request_has_user_agent_headers(examples_dir):
    collection = Collection('foobar')
    request = Request(
        collection=collection,
        shape=os.path.join(examples_dir, 'asf_example.json'),
        spatial=BBox(-107, 40, -105, 42),
    )
    responses.add(
        responses.POST,
        expected_submit_url(collection.id),
        status=200,
        json=expected_job(collection.id, 'abcd-1234'),
    )

    Client(should_validate_auth=False).submit(request)

    assert len(responses.calls) == 1
    assert len(responses.calls) == 1
    assert responses.calls[0].request is not None
    assert responses.calls[0].request.headers is not None
    headers = responses.calls[0].request.headers
    assert 'User-Agent' in headers
    user_agent_header = headers['User-Agent']
    assert re.match(expected_user_agent_header_regex(), user_agent_header)


@responses.activate
def test_post_request_has_default_label(examples_dir):
    collection = Collection('foobar')
    request = Request(
        collection=collection,
        shape=os.path.join(examples_dir, 'asf_example.json'),
        spatial=BBox(-107, 40, -105, 42),
    )
    responses.add(
        responses.POST,
        expected_submit_url(collection.id),
        status=200,
        json=expected_job(collection.id, 'abcd-1234'),
    )

    Client(should_validate_auth=False).submit(request)
    form_data_params = parse_multipart_data(responses.calls[0].request)
    label = form_data_params['label']
    assert label == DEFAULT_JOB_LABEL


@responses.activate
def test_user_labels_and_default_label(examples_dir):
    collection = Collection('foobar')
    request = Request(
        collection=collection,
        shape=os.path.join(examples_dir, 'asf_example.json'),
        spatial=BBox(-107, 40, -105, 42),
        labels=['one', 'two'],
    )
    responses.add(
        responses.POST,
        expected_submit_url(collection.id),
        status=200,
        json=expected_job(collection.id, 'abcd-1234'),
    )

    Client(should_validate_auth=False).submit(request)
    form_data_params = parse_multipart_data(responses.calls[0].request)
    label = form_data_params['label']
    assert label == ['one', 'two', DEFAULT_JOB_LABEL]


@responses.activate
@pytest.mark.parametrize('spatial', [None, WKT('POINT(-40 10)')])
def test_preview_and_submit_do_not_mutate_user_labels(monkeypatch, spatial):
    monkeypatch.delenv('EXCLUDE_DEFAULT_LABEL', raising=False)
    labels = ['science-run']
    request = Request(collection=Collection('foobar'), spatial=spatial, labels=labels)
    client = Client(should_validate_auth=False)
    responses.add(
        responses.POST,
        client._submit_url(request),
        status=200,
        json=expected_job(request.collection.id, 'abcd-1234'),
    )

    first_url = client.request_as_url(request)
    assert client.request_as_url(request) == first_url
    client.request_as_curl(request)
    assert client.submit(request) == 'abcd-1234'

    assert labels == ['science-run']
    assert request.labels is labels
    http_request = responses.calls[0].request
    if request.is_edr_request():
        sent_labels = json.loads(http_request.body)['label']
    else:
        sent_labels = parse_multipart_data(http_request)['label']
    assert sent_labels == ['science-run', DEFAULT_JOB_LABEL]


@responses.activate
def test_user_labels_and_no_default_label(examples_dir):
    collection = Collection('foobar')
    request = Request(
        collection=collection,
        shape=os.path.join(examples_dir, 'asf_example.json'),
        spatial=BBox(-107, 40, -105, 42),
        labels=['one', 'two'],
    )
    responses.add(
        responses.POST,
        expected_submit_url(collection.id),
        status=200,
        json=expected_job(collection.id, 'abcd-1234'),
    )

    origninal_exclude_label = os.getenv('EXCLUDE_DEFAULT_LABEL')

    os.environ['EXCLUDE_DEFAULT_LABEL'] = 'true'

    Client(should_validate_auth=False).submit(request)
    form_data_params = parse_multipart_data(responses.calls[0].request)
    label = form_data_params['label']
    assert label == ['one', 'two']

    os.environ['EXCLUDE_DEFAULT_LABEL'] = origninal_exclude_label or ''


@pytest.mark.parametrize(
    'param,expected',
    [
        ({'crs': 'epsg:3141'}, 'outputcrs=epsg:3141'),
        ({'destination_url': 's3://bucket'}, 'destinationUrl=s3://bucket'),
        ({'format': 'r2d2/hologram'}, 'format=r2d2/hologram'),
        ({'granule_id': ['G1', 'G2', 'G3']}, 'granuleId=G1,G2,G3'),
        (
            {'granule_name': ['abc*123', 'ab?d123', 'abcd123']},
            'granuleName=abc*123&granuleName=ab?d123&granuleName=abcd123',
        ),
        ({'height': 200}, 'height=200'),
        ({'interpolation': 'nearest'}, 'interpolation=nearest'),
        ({'max_results': 7}, 'maxResults=7'),
        ({'scale_extent': [1.0, 2.0, 1.0, 4.0]}, 'scaleExtent=1.0,2.0,1.0,4.0'),
        ({'scale_size': [1.0, 2.0]}, 'scaleSize=1.0,2.0'),
        ({'width': 100}, 'width=100'),
        ({'concatenate': True}, 'concatenate=true'),
        ({'grid': 'theGridName'}, 'grid=theGridName'),
        ({'extend': ['lat', 'lon']}, 'extend=lat&extend=lon'),
        ({'extend': ['singleDimension']}, 'extend=singleDimension'),
    ],
)
@responses.activate
def test_request_has_query_param(param, expected):
    expected += '&forceAsync=true&variable=all'
    collection = Collection('foobar')
    request = Request(collection=collection, **param)
    responses.add(
        responses.POST,
        expected_submit_url(collection.id),
        status=200,
        json=expected_job(collection.id, 'abcd-1234'),
    )

    Client(should_validate_auth=False).submit(request)

    assert len(responses.calls) == 1

    body_params = parse_multipart_data(responses.calls[0].request)
    expected_params = construct_expected_params(expected)

    assert body_params == expected_params


@responses.activate
@pytest.mark.parametrize(
    'variables,expected',
    [
        (['one'], 'one'),
        (['red_var', 'green_var', 'blue_var'], 'red_var,green_var,blue_var'),
        (['/var/with/a/path'], '/var/with/a/path'),
        (['/group/var_a', '/group/var_b'], '/group/var_a,/group/var_b'),
    ],
)
def test_request_has_variables(variables, expected):
    collection = Collection('foobar')
    request = Request(collection=collection, variables=variables)
    responses.add(
        responses.POST,
        expected_submit_url(collection.id, expected),
        status=200,
        json=expected_job(collection.id, 'abcd-1234'),
    )

    Client(should_validate_auth=False).submit(request)

    form_data_params = parse_multipart_data(responses.calls[0].request)
    assert form_data_params['variable'] == expected


@responses.activate
def test_request_with_many_variables_sends_single_variable_part():
    """Harmony limits the number of multipart form parts, so many variables must be sent
    as a single comma separated form part rather than one part per variable."""
    collection = Collection('foobar')
    variables = [f'/group/var_{i}' for i in range(1000)]
    request = Request(collection=collection, variables=variables)
    responses.add(
        responses.POST,
        expected_submit_url(collection.id),
        status=200,
        json=expected_job(collection.id, 'abcd-1234'),
    )

    Client(should_validate_auth=False).submit(request)

    http_request = responses.calls[0].request
    assert http_request.body.count(b'name="variable"') == 1
    form_data_params = parse_multipart_data(http_request)
    assert form_data_params['variable'] == ','.join(variables)


@responses.activate
def test_status():
    collection = Collection(id='C333666999-EOSDIS')
    job_id = '21469294-d6f7-42cc-89f2-c81990a5d7f4'
    exp_job = expected_job(collection.id, job_id)
    expected_status = {
        'status': exp_job['status'],
        'message': exp_job['message'],
        'progress': exp_job['progress'],
        'created_at': dateutil.parser.parse(exp_job['createdAt']),
        'updated_at': dateutil.parser.parse(exp_job['updatedAt']),
        'data_expiration': dateutil.parser.parse(exp_job['dataExpiration']),
        'created_at_local': dateutil.parser.parse(exp_job['createdAt'])
        .replace(microsecond=0)
        .astimezone()
        .isoformat(),
        'updated_at_local': dateutil.parser.parse(exp_job['updatedAt'])
        .replace(microsecond=0)
        .astimezone()
        .isoformat(),
        'data_expiration_local': dateutil.parser.parse(exp_job['dataExpiration'])
        .replace(microsecond=0)
        .astimezone()
        .isoformat(),
        'request': exp_job['request'],
        'num_input_granules': exp_job['numInputGranules'],
    }
    responses.add(responses.GET, expected_status_url(job_id), status=200, json=exp_job)

    actual_status = Client(should_validate_auth=False).status(job_id)

    assert len(responses.calls) == 1
    assert responses.calls[0].request is not None
    assert urllib.parse.unquote(responses.calls[0].request.url) == expected_status_url(job_id)
    assert actual_status == expected_status


@responses.activate
def test_status_with_errors():
    collection = Collection(id='C333666999-EOSDIS')
    job_id = '21469294-d6f7-42cc-89f2-c81990a5d7f4'
    exp_job = expected_job(collection.id, job_id)
    exp_job['errors'] = ['some error']
    expected_status = {
        'status': exp_job['status'],
        'message': exp_job['message'],
        'progress': exp_job['progress'],
        'created_at': dateutil.parser.parse(exp_job['createdAt']),
        'updated_at': dateutil.parser.parse(exp_job['updatedAt']),
        'data_expiration': dateutil.parser.parse(exp_job['dataExpiration']),
        'created_at_local': dateutil.parser.parse(exp_job['createdAt'])
        .replace(microsecond=0)
        .astimezone()
        .isoformat(),
        'updated_at_local': dateutil.parser.parse(exp_job['updatedAt'])
        .replace(microsecond=0)
        .astimezone()
        .isoformat(),
        'data_expiration_local': dateutil.parser.parse(exp_job['dataExpiration'])
        .replace(microsecond=0)
        .astimezone()
        .isoformat(),
        'request': exp_job['request'],
        'errors': ['some error'],
        'num_input_granules': exp_job['numInputGranules'],
    }
    responses.add(responses.GET, expected_status_url(job_id), status=200, json=exp_job)

    actual_status = Client(should_validate_auth=False).status(job_id)

    assert actual_status == expected_status


@responses.activate
def test_status_no_key_error_on_missing_expiration():
    collection = Collection(id='C333666999-EOSDIS')
    job_id = '21469294-d6f7-42cc-89f2-c81990a5d7f4'
    exp_job = expected_job(collection.id, job_id)
    del exp_job['dataExpiration']
    expected_status = {
        'status': exp_job['status'],
        'message': exp_job['message'],
        'progress': exp_job['progress'],
        'created_at': dateutil.parser.parse(exp_job['createdAt']),
        'updated_at': dateutil.parser.parse(exp_job['updatedAt']),
        'created_at_local': dateutil.parser.parse(exp_job['createdAt'])
        .replace(microsecond=0)
        .astimezone()
        .isoformat(),
        'updated_at_local': dateutil.parser.parse(exp_job['updatedAt'])
        .replace(microsecond=0)
        .astimezone()
        .isoformat(),
        'request': exp_job['request'],
        'num_input_granules': exp_job['numInputGranules'],
    }
    responses.add(responses.GET, expected_status_url(job_id), status=200, json=exp_job)

    actual_status = Client(should_validate_auth=False).status(job_id)
    assert actual_status == expected_status


@responses.activate
def test_progress():
    collection = Collection(id='C333666999-EOSDIS')
    job_id = '21469294-d6f7-42cc-89f2-c81990a5d7f4'
    exp_job = expected_job(collection.id, job_id)
    expected_progress = int(exp_job['progress']), exp_job['status'], exp_job['message']
    responses.add(responses.GET, expected_status_url(job_id), status=200, json=exp_job)

    actual_progress = Client(should_validate_auth=False).progress(job_id)

    assert len(responses.calls) == 1
    assert responses.calls[0].request is not None
    assert urllib.parse.unquote(responses.calls[0].request.url) == expected_status_url(job_id)
    assert actual_progress == expected_progress


@responses.activate
def test_poll_job_statuses():
    job_ids = ['job-1', 'job-2']
    exp_body = {
        'jobStatuses': [
            {'jobID': 'job-1', 'status': 'running', 'progress': 42},
            {'jobID': 'job-2', 'status': 'successful', 'progress': 100},
        ],
        'notFoundJobIDs': [],
    }
    responses.add(
        responses.POST, expected_job_status_batch_url(), status=200, json=exp_body
    )

    statuses = Client(should_validate_auth=False)._poll_job_statuses(job_ids)

    assert len(responses.calls) == 1
    assert json.loads(responses.calls[0].request.body) == {'jobIDs': job_ids}
    assert statuses == {
        'job-1': {'jobID': 'job-1', 'status': 'running', 'progress': 42},
        'job-2': {'jobID': 'job-2', 'status': 'successful', 'progress': 100},
    }


@responses.activate
def test_poll_job_statuses_chunks_large_batches():
    job_ids = [f'job-{i}' for i in range(4001)]

    def make_response(request):
        chunk = json.loads(request.body)['jobIDs']
        body = {
            'jobStatuses': [
                {'jobID': job_id, 'status': 'successful', 'progress': 100} for job_id in chunk
            ],
            'notFoundJobIDs': [],
        }
        return (200, {}, json.dumps(body))

    responses.add_callback(
        responses.POST, expected_job_status_batch_url(), callback=make_response
    )

    statuses = Client(should_validate_auth=False)._poll_job_statuses(job_ids)

    assert len(responses.calls) == 3
    call_sizes = [len(json.loads(call.request.body)['jobIDs']) for call in responses.calls]
    assert call_sizes == [2000, 2000, 1]
    assert len(statuses) == len(job_ids)


@responses.activate
def test_poll_job_statuses_raises_on_not_found():
    job_ids = ['job-1', 'missing-job']
    exp_body = {
        'jobStatuses': [{'jobID': 'job-1', 'status': 'successful', 'progress': 100}],
        'notFoundJobIDs': ['missing-job'],
    }
    responses.add(
        responses.POST, expected_job_status_batch_url(), status=200, json=exp_body
    )

    with pytest.raises(Exception, match='missing-job'):
        Client(should_validate_auth=False)._poll_job_statuses(job_ids)


@responses.activate
def test_pause():
    collection = Collection(id='C333666999-EOSDIS')
    job_id = '21469294-d6f7-42cc-89f2-c81990a5d7f4'
    exp_job = expected_paused_job(collection, job_id)
    responses.add(responses.GET, expected_pause_url(job_id), status=200, json=exp_job)

    Client(should_validate_auth=False).pause(job_id)

    assert len(responses.calls) == 1
    assert responses.calls[0].request is not None
    assert urllib.parse.unquote(responses.calls[0].request.url) == expected_pause_url(job_id)


@responses.activate
def test_pause_conflict_error():
    job_id = '21469294-d6f7-42cc-89f2-c81990a5d7f4'
    exp_json = {
        'code': 'harmony.ConflictError',
        'description': 'Error: Job status cannot be updated from successful to paused.',
    }

    responses.add(responses.GET, expected_pause_url(job_id), status=409, json=exp_json)

    with pytest.raises(Exception) as e:
        Client(should_validate_auth=False).pause(job_id)
    assert (
        str(e.value)
        == "('Conflict', 'Error: Job status cannot be updated from successful to paused.')"
    )


@responses.activate
def test_resume():
    collection = Collection(id='C333666999-EOSDIS')
    job_id = '21469294-d6f7-42cc-89f2-c81990a5d7f4'
    exp_job = expected_paused_job(collection, job_id)
    responses.add(responses.GET, expected_resume_url(job_id), status=200, json=exp_job)

    Client(should_validate_auth=False).resume(job_id)

    assert len(responses.calls) == 1
    assert responses.calls[0].request is not None
    assert urllib.parse.unquote(responses.calls[0].request.url) == expected_resume_url(job_id)


@responses.activate
def test_resume_conflict_error():
    job_id = '21469294-d6f7-42cc-89f2-c81990a5d7f4'
    exp_json = {
        'code': 'harmony.ConflictError',
        'description': 'Error: Job status is running - only paused jobs can be resumed.',
    }

    responses.add(responses.GET, expected_resume_url(job_id), status=409, json=exp_json)

    with pytest.raises(Exception) as e:
        Client(should_validate_auth=False).resume(job_id)
    assert (
        str(e.value)
        == "('Conflict', 'Error: Job status is running - only paused jobs can be resumed.')"
    )


@responses.activate
def test_cancel():
    collection = Collection(id='C333666999-EOSDIS')
    job_id = '21469294-d6f7-42cc-89f2-c81990a5d7f4'
    exp_job = expected_paused_job(collection, job_id)
    responses.add(responses.GET, expected_cancel_url(job_id), status=200, json=exp_job)

    Client(should_validate_auth=False).cancel(job_id)

    assert len(responses.calls) == 1
    assert responses.calls[0].request is not None
    assert urllib.parse.unquote(responses.calls[0].request.url) == expected_cancel_url(job_id)


@responses.activate
def test_cancel_conflict_error():
    job_id = '21469294-d6f7-42cc-89f2-c81990a5d7f4'
    exp_json = {
        'code': 'harmony.ConflictError',
        'description': 'Error: Job status cannot be updated from successful to canceled.',
    }

    responses.add(responses.GET, expected_cancel_url(job_id), status=409, json=exp_json)

    with pytest.raises(Exception) as e:
        Client(should_validate_auth=False).cancel(job_id)
    assert (
        str(e.value)
        == "('Conflict', 'Error: Job status cannot be updated from successful to canceled.')"
    )


@pytest.mark.parametrize(
    'show_progress',
    [
        (True),
        (False),
    ],
)
def test_wait_for_processing_with_show_progress(mocker, show_progress):
    # Each tick of the polling loop calls the lightweight _poll_progress() (no message);
    # only once a terminal status is reached does the loop make one more call to the full
    # progress() to get the authoritative message.
    expected_progress = [
        (80, 'running'),
        (90, 'running'),
        (100, 'successful'),
    ]
    expected_final = (100, 'successful', 'The job was successful')
    job_id = '12345'

    progressbar_mock = mocker.Mock()
    progressbar_mock.__enter__ = lambda _: progressbar_mock
    progressbar_mock.__exit__ = lambda a, b, d, c: None
    mocker.patch('harmony.client.progressbar.ProgressBar', return_value=progressbar_mock)

    sleep_mock = mocker.Mock()
    mocker.patch('harmony.client.time.sleep', sleep_mock)

    poll_progress_mock = mocker.Mock(side_effect=expected_progress)
    mocker.patch('harmony.client.Client._poll_progress', poll_progress_mock)

    progress_mock = mocker.Mock(return_value=expected_final)
    mocker.patch('harmony.client.Client.progress', progress_mock)

    client = Client(should_validate_auth=False)
    client.wait_for_processing(job_id, show_progress=show_progress)

    poll_progress_mock.assert_called_with(job_id)
    assert poll_progress_mock.call_count == len(expected_progress)
    progress_mock.assert_called_once_with(job_id)
    if show_progress:
        for n, _ in expected_progress:
            progressbar_mock.update.assert_any_call(int(n))
    else:
        assert sleep_mock.call_count == len(expected_progress)


@pytest.mark.parametrize(
    'show_progress',
    [
        (True),
        (False),
    ],
)
def test_wait_for_processing_with_failed_status(mocker, show_progress):
    job_id = '12345'

    progressbar_mock = mocker.Mock()
    progressbar_mock.__enter__ = lambda _: progressbar_mock
    progressbar_mock.__exit__ = lambda a, b, d, c: None
    mocker.patch('harmony.client.progressbar.ProgressBar', return_value=progressbar_mock)

    poll_progress_mock = mocker.Mock(side_effect=[(0, 'failed')])
    mocker.patch('harmony.client.Client._poll_progress', poll_progress_mock)

    progress_mock = mocker.Mock(side_effect=[(0, 'failed', 'Pod exploded')])
    mocker.patch('harmony.client.Client.progress', progress_mock)

    client = Client(should_validate_auth=False)

    with pytest.raises(ProcessingFailedException) as e:
        client.wait_for_processing(job_id, show_progress=show_progress)
    assert e.exconly() == 'harmony.client.ProcessingFailedException: Pod exploded'


@pytest.mark.parametrize(
    'show_progress',
    [
        (True),
        (False),
    ],
)
def test_wait_for_processing_with_paused_status(mocker, show_progress):
    expected_progress = [
        (10, 'running'),
        (10, 'paused'),
    ]
    job_id = '12345'

    sleep_mock = mocker.Mock()
    mocker.patch('harmony.client.time.sleep', sleep_mock)

    progressbar_mock = mocker.Mock()
    progressbar_mock.__enter__ = lambda _: progressbar_mock
    progressbar_mock.__exit__ = lambda a, b, d, c: None
    mocker.patch('harmony.client.progressbar.ProgressBar', return_value=progressbar_mock)

    poll_progress_mock = mocker.Mock(side_effect=expected_progress)
    mocker.patch('harmony.client.Client._poll_progress', poll_progress_mock)

    progress_mock = mocker.Mock(side_effect=[(10, 'paused', 'Job paused')])
    mocker.patch('harmony.client.Client.progress', progress_mock)

    client = Client(should_validate_auth=False)
    client.wait_for_processing(job_id, show_progress=show_progress)

    poll_progress_mock.assert_called_with(job_id)
    progress_mock.assert_called_once_with(job_id)
    if show_progress:
        for n, _ in expected_progress:
            progressbar_mock.update.assert_any_call(int(n))
    else:
        # sleep should be called just once since the second status update returned 'paused'
        assert sleep_mock.call_count == 1


@responses.activate
@pytest.mark.parametrize(
    'show_progress',
    [
        (True),
        (False),
    ],
)
@pytest.mark.parametrize('link_type', [LinkType.http, LinkType.https, LinkType.s3])
def test_result_json(mocker, show_progress, link_type):
    expected_json = '{}'
    job_id = '1234'

    wait_mock = mocker.Mock()
    mocker.patch('harmony.client.Client.wait_for_processing', wait_mock)

    responses.add(
        responses.GET, expected_status_url(job_id, link_type), status=200, json=expected_json
    )
    client = Client(should_validate_auth=False)
    actual_json = client.result_json(job_id, show_progress=show_progress, link_type=link_type)

    assert actual_json == expected_json
    wait_mock.assert_called_with(job_id, show_progress)


@responses.activate
@pytest.mark.parametrize(
    'show_progress',
    [
        (True),
        (False),
    ],
)
@pytest.mark.parametrize('link_type', [LinkType.http, LinkType.https, LinkType.s3])
def test_result_json_with_failed_request_doesnt_throw_exception(mocker, show_progress, link_type):
    expected_json = '{"status": "failed", "message": "Pod exploded"}'
    job_id = '1234'

    wait_mock = mocker.Mock(side_effect=ProcessingFailedException(job_id, 'Pod exploded'))
    mocker.patch('harmony.client.Client.wait_for_processing', wait_mock)

    responses.add(responses.GET, expected_status_url(job_id), status=200, json=expected_json)
    client = Client(should_validate_auth=False)
    actual_json = client.result_json(job_id, show_progress=show_progress)

    assert actual_json == expected_json
    wait_mock.assert_called_with(job_id, show_progress)


@pytest.mark.parametrize(
    'show_progress',
    [
        (True),
        (False),
    ],
)
@pytest.mark.parametrize('link_type', [LinkType.http, LinkType.https, LinkType.s3])
def test_result_urls(mocker, show_progress, link_type):
    collection = Collection(id='C1940468263-POCLOUD')
    job_id = '1234'
    expected_json = expected_job(collection.id, job_id, link_type)
    expected_urls = [fake_data_url(link_type)]

    result_json_mock = mocker.Mock(return_value=expected_json)
    processing_mock = mocker.Mock(return_value=None)
    mocker.patch('harmony.client.Client._get_json', result_json_mock)
    mocker.patch('harmony.client.Client.wait_for_processing', processing_mock)

    client = Client(should_validate_auth=False)
    actual_urls = list(
        client.result_urls(job_id, show_progress=show_progress, link_type=link_type)
    )

    assert actual_urls == expected_urls
    result_json_mock.assert_called_with(
        f'https://harmony.earthdata.nasa.gov/jobs/{job_id}?linktype={link_type.value}'
    )


@pytest.mark.parametrize(
    'show_progress',
    [
        (True),
        (False),
    ],
)
@pytest.mark.parametrize('link_type', [LinkType.http, LinkType.https, LinkType.s3])
def test_result_url_paging(mocker, show_progress, link_type):
    collection = Collection(id='C1940468263-POCLOUD')
    job_id = '1234'
    next_link = {
        'href': f'https://harmony.earthdata.nasa.gov/jobs/{job_id}?linktype={link_type.value}&page=2',
        'rel': 'next',
    }
    expected_json_first_page = expected_job(collection.id, job_id, link_type, [next_link])
    expected_json_last_page = expected_job(collection.id, job_id, link_type)
    expected_urls = [fake_data_url(link_type), fake_data_url(link_type)]

    get_json_mock = mocker.Mock(side_effect=[expected_json_first_page, expected_json_last_page])
    processing_mock = mocker.Mock(return_value=None)
    mocker.patch('harmony.client.Client._get_json', get_json_mock)
    mocker.patch('harmony.client.Client.wait_for_processing', processing_mock)

    client = Client(should_validate_auth=False)
    actual_urls = list(
        client.result_urls(job_id, show_progress=show_progress, link_type=link_type)
    )

    assert actual_urls == expected_urls
    get_json_mock.assert_any_call(
        f'https://harmony.earthdata.nasa.gov/jobs/{job_id}?linktype={link_type.value}'
    )
    get_json_mock.assert_any_call(
        f'https://harmony.earthdata.nasa.gov/jobs/{job_id}?linktype={link_type.value}&page=2'
    )


@pytest.mark.parametrize(
    'page,limit,expected_page',
    [
        (2, None, 2),
        (None, 5, 1),  # limit with no page defaults to page 1
        (2, 5, 2),
    ],
)
def test_result_urls_with_page_and_limit_builds_query_params(
    mocker, page, limit, expected_page
):
    collection = Collection(id='C1940468263-POCLOUD')
    job_id = '1234'
    expected_json = expected_job(collection.id, job_id, LinkType.https)

    get_json_mock = mocker.Mock(return_value=expected_json)
    mocker.patch('harmony.client.Client._get_json', get_json_mock)
    mocker.patch('harmony.client.Client.wait_for_processing', mocker.Mock(return_value=None))

    client = Client(should_validate_auth=False)
    actual_urls = list(client.result_urls(job_id, page=page, limit=limit))

    expected_url = (
        f'https://harmony.earthdata.nasa.gov/jobs/{job_id}?linktype={LinkType.https.value}'
        f'&page={expected_page}'
    )
    if limit is not None:
        expected_url += f'&limit={limit}'
    get_json_mock.assert_called_once_with(expected_url)
    assert actual_urls == [fake_data_url()]


@pytest.mark.parametrize(
    'page,limit',
    [
        (0, None),
        (-1, None),
        (1.5, None),
        ('1', None),
        (True, None),
        (None, 0),
        (None, 2001),
        (None, -5),
        (None, 1.5),
        (None, '10'),
        (None, True),
    ],
)
def test_result_urls_rejects_invalid_page_and_limit(mocker, page, limit):
    mocker.patch('harmony.client.Client.wait_for_processing', mocker.Mock(return_value=None))
    client = Client(should_validate_auth=False)

    with pytest.raises(ValueError):
        list(client.result_urls('1234', page=page, limit=limit))


def test_result_urls_with_page_does_not_follow_next_link(mocker):
    collection = Collection(id='C1940468263-POCLOUD')
    job_id = '1234'
    next_link = {
        'href': f'https://harmony.earthdata.nasa.gov/jobs/{job_id}?linktype=https&page=2',
        'rel': 'next',
    }
    expected_json = expected_job(collection.id, job_id, LinkType.https, [next_link])

    get_json_mock = mocker.Mock(return_value=expected_json)
    mocker.patch('harmony.client.Client._get_json', get_json_mock)
    mocker.patch('harmony.client.Client.wait_for_processing', mocker.Mock(return_value=None))

    client = Client(should_validate_auth=False)
    actual_urls = list(client.result_urls(job_id, page=1))

    assert actual_urls == [fake_data_url()]
    get_json_mock.assert_called_once()


def test_result_urls_with_page_beyond_last_result_returns_empty_list(mocker):
    collection = Collection(id='C1940468263-POCLOUD')
    job_id = '1234'
    expected_json = expected_job(collection.id, job_id, LinkType.https)
    expected_json['links'] = [link for link in expected_json['links'] if link['rel'] != 'data']

    mocker.patch('harmony.client.Client._get_json', mocker.Mock(return_value=expected_json))
    mocker.patch('harmony.client.Client.wait_for_processing', mocker.Mock(return_value=None))

    client = Client(should_validate_auth=False)
    actual_urls = list(client.result_urls(job_id, page=99))

    assert actual_urls == []


def test_result_urls_allow_incomplete_skips_waiting(mocker):
    collection = Collection(id='C1940468263-POCLOUD')
    job_id = '1234'
    expected_json = expected_job(collection.id, job_id, LinkType.https)

    mocker.patch('harmony.client.Client._get_json', mocker.Mock(return_value=expected_json))
    wait_mock = mocker.Mock(return_value=None)
    mocker.patch('harmony.client.Client.wait_for_processing', wait_mock)

    client = Client(should_validate_auth=False)
    actual_urls = list(client.result_urls(job_id, allow_incomplete=True))

    assert actual_urls == [fake_data_url()]
    wait_mock.assert_not_called()


def test_result_urls_default_waits_for_terminal_state(mocker):
    collection = Collection(id='C1940468263-POCLOUD')
    job_id = '1234'
    expected_json = expected_job(collection.id, job_id, LinkType.https)

    mocker.patch('harmony.client.Client._get_json', mocker.Mock(return_value=expected_json))
    wait_mock = mocker.Mock(return_value=None)
    mocker.patch('harmony.client.Client.wait_for_processing', wait_mock)

    client = Client(should_validate_auth=False)
    list(client.result_urls(job_id))

    wait_mock.assert_called_once_with(job_id, False)


@pytest.mark.parametrize(
    'overwrite',
    [
        (True),
        (False),
    ],
)
def test_download_file(overwrite):
    # On first iteration, the local file is created with 'incorrect' data
    #   - overwrite is True so local file is overwritten with expected_data
    #   - assert filename and data are correct
    # On second iteration, the local file is not overwritten
    #   - AssertionError is thrown by pytest responses because no GET is actually performed
    #   - assert filename and data are still correct
    #   - local test file is deleted
    expected_data = bytes('abcde', encoding='utf-8')
    unexpected_data = bytes('vwxyz', encoding='utf-8')
    expected_filename = 'pytest_tempfile.temp'
    url = 'http://example.com/' + expected_filename
    actual_output = None

    with io.BytesIO() as file_obj:
        file_obj.write(expected_data)
        file_obj.seek(0)

        if overwrite:
            with open(expected_filename, 'wb') as f:
                f.write(unexpected_data)

            with responses.RequestsMock() as resp_mock:
                resp_mock.add(responses.GET, url, body=file_obj.read(), stream=True)
                client = Client(should_validate_auth=False)
                actual_output = client._download_file(url, overwrite=overwrite)
        else:
            with pytest.raises(AssertionError):
                # throws AssertionError because requests GET is never actually called here
                with responses.RequestsMock() as resp_mock:
                    resp_mock.add(responses.GET, url, body=file_obj.read(), stream=True)
                    client = Client(should_validate_auth=False)
                    actual_output = client._download_file(url, overwrite=overwrite)

    assert actual_output == expected_filename
    with open(expected_filename, 'rb') as temp_file:
        data = temp_file.read()
        assert data == expected_data

    if not overwrite:
        os.unlink(expected_filename)


def test_download_file_raises_on_error_status():
    # An error response must not be written to disk as if it were data.
    expected_filename = 'pytest_error_tempfile.temp'
    url = 'http://example.com/' + expected_filename

    with responses.RequestsMock() as resp_mock:
        resp_mock.add(responses.GET, url, body='Not authorized', status=403, stream=True)
        client = Client(should_validate_auth=False)
        with pytest.raises(requests.exceptions.HTTPError):
            client._download_file(url, overwrite=True)

    assert not os.path.isfile(expected_filename)


@pytest.mark.parametrize('authenticated', [False, True])
@pytest.mark.parametrize('opendap', [False, True])
def test_download_file_interrupted_transfer_can_be_retried(
    mocker, tmp_path, authenticated, opendap
):
    client = Client(should_validate_auth=False)
    host = 'opendap.example.com' if opendap else 'example.com'
    url = f'https://{host}/data.nc'
    destination = tmp_path / 'data.nc'
    if authenticated:
        client._authenticated_hosts.add(host)
    session = mocker.Mock()
    response = mocker.MagicMock()
    response.__enter__.return_value = response
    getattr(session, 'post' if opendap else 'get').return_value = response
    mocker.patch.object(client, '_session', return_value=session)
    response.raw.read.side_effect = [
        b'partial',
        requests.exceptions.ConnectionError('interrupted'),
    ]

    with pytest.raises(requests.exceptions.ConnectionError, match='interrupted'):
        client.download(url, directory=str(tmp_path)).result(timeout=5)

    assert not destination.exists()
    assert list(tmp_path.iterdir()) == []
    assert (host in client._authenticated_hosts) == authenticated

    response.raw.read.side_effect = [b'complete data', b'']
    result = client.download(url, directory=str(tmp_path)).result(timeout=5)

    assert result == str(destination)
    assert destination.read_bytes() == b'complete data'
    assert list(tmp_path.iterdir()) == [destination]
    assert host in client._authenticated_hosts
    assert getattr(session, 'post' if opendap else 'get').call_count == 2


@pytest.mark.parametrize('opendap', [False, True])
def test_download_file_interrupted_overwrite_preserves_existing_file(mocker, tmp_path, opendap):
    client = Client(should_validate_auth=False)
    host = 'opendap.example.com' if opendap else 'example.com'
    url = f'https://{host}/data.nc'
    destination = tmp_path / 'data.nc'
    destination.write_bytes(b'existing complete data')
    session = mocker.Mock()
    response = mocker.MagicMock()
    response.__enter__.return_value = response
    getattr(session, 'post' if opendap else 'get').return_value = response
    mocker.patch.object(client, '_session', return_value=session)
    response.raw.read.side_effect = [b'partial', OSError('stream failed')]

    with pytest.raises(OSError, match='stream failed'):
        client._download_file(url, directory=str(tmp_path), overwrite=True)

    assert destination.read_bytes() == b'existing complete data'
    assert list(tmp_path.iterdir()) == [destination]
    assert host not in client._authenticated_hosts

    response.raw.read.side_effect = [b'replacement data', b'']
    client._download_file(url, directory=str(tmp_path), overwrite=True)

    assert destination.read_bytes() == b'replacement data'
    assert list(tmp_path.iterdir()) == [destination]


@pytest.mark.parametrize('existing', [False, True])
def test_download_file_only_replaces_destination_after_complete_transfer(
    mocker, tmp_path, existing
):
    client = Client(should_validate_auth=False)
    destination = tmp_path / 'data.nc'
    if existing:
        destination.write_bytes(b'original')
    session = mocker.Mock()
    response = mocker.MagicMock()
    response.__enter__.return_value = response
    session.get.return_value = response
    mocker.patch.object(client, '_session', return_value=session)
    chunks = iter([b'first', b'second', b''])

    def read_chunk(_size):
        if existing:
            assert destination.read_bytes() == b'original'
        else:
            assert not destination.exists()
        return next(chunks)

    response.raw.read.side_effect = read_chunk
    client._download_file('https://example.com/data.nc', directory=str(tmp_path), overwrite=True)

    assert destination.read_bytes() == b'firstsecond'
    assert list(tmp_path.iterdir()) == [destination]


@pytest.mark.parametrize('existing', [False, True])
def test_download_file_replacement_failure_cleans_temporary_file(mocker, tmp_path, existing):
    client = Client(should_validate_auth=False)
    destination = tmp_path / 'data.nc'
    if existing:
        destination.write_bytes(b'original')
    mocker.patch('harmony.client.os.replace', side_effect=PermissionError('cannot replace'))
    url = 'https://example.com/data.nc'

    with responses.RequestsMock() as resp_mock:
        resp_mock.add(responses.GET, url, body=b'complete data', stream=True)
        with pytest.raises(PermissionError, match='cannot replace'):
            client._download_file(url, directory=str(tmp_path), overwrite=True)

    if existing:
        assert destination.read_bytes() == b'original'
        assert list(tmp_path.iterdir()) == [destination]
    else:
        assert not destination.exists()
        assert list(tmp_path.iterdir()) == []
    assert 'example.com' not in client._authenticated_hosts


@pytest.mark.skipif(os.name == 'nt', reason='POSIX file permissions')
def test_download_file_preserves_destination_permissions(tmp_path):
    client = Client(should_validate_auth=False)
    destination = tmp_path / 'data.nc'
    destination.write_bytes(b'original')
    destination.chmod(0o640)
    url = 'https://example.com/data.nc'

    with responses.RequestsMock() as resp_mock:
        resp_mock.add(responses.GET, url, body=b'complete data', stream=True)
        client._download_file(url, directory=str(tmp_path), overwrite=True)

    assert destination.read_bytes() == b'complete data'
    assert destination.stat().st_mode & 0o777 == 0o640
    assert list(tmp_path.iterdir()) == [destination]


def test_download_opendap_file():
    expected_data = bytes('abcde', encoding='utf-8')
    filename = 'SC:ATL03.006:264549068'
    expected_filename = 'SC_ATL03.006_264549068'
    query = '?dap4.ce=/ds_surf_type[0:1:4]'
    path = 'https://opendap.uat.earthdata.nasa.gov/collections/C1261703111-EEDTEST/granules/'
    url = path + filename + query
    actual_output = None

    with io.BytesIO() as file_obj:
        file_obj.write(expected_data)
        file_obj.seek(0)
        with responses.RequestsMock() as resp_mock:
            resp_mock.add(
                responses.POST,
                path + filename,
                body=file_obj.read(),
                stream=True,
                match=[
                    responses.matchers.urlencoded_params_matcher(
                        {'dap4.ce': '/ds_surf_type[0:1:4]'}
                    )
                ],
            )
            client = Client(should_validate_auth=False)
            actual_output = client._download_file(url, overwrite=False)
    assert actual_output == expected_filename
    with open(expected_filename, 'rb') as temp_file:
        data = temp_file.read()
        assert data == expected_data

    os.unlink(actual_output)


def test_download_file_marks_host_authenticated_after_success():
    filename = 'pytest_marks_host_authenticated.temp'
    url = 'http://example.com/' + filename

    with responses.RequestsMock() as resp_mock:
        resp_mock.add(responses.GET, url, body=b'abcde', stream=True)
        client = Client(should_validate_auth=False)
        client._download_file(url, overwrite=True)

    assert 'example.com' in client._authenticated_hosts
    os.unlink(filename)


def test_download_file_skips_host_lock_once_authenticated(mocker):
    filename = 'pytest_already_authenticated.temp'
    url = 'http://example.com/' + filename
    client = Client(should_validate_auth=False)
    client._authenticated_hosts.add('example.com')
    host_lock_spy = mocker.spy(client, '_host_lock')

    with responses.RequestsMock() as resp_mock:
        resp_mock.add(responses.GET, url, body=b'abcde', stream=True)
        client._download_file(url, overwrite=True)

    host_lock_spy.assert_not_called()
    os.unlink(filename)


def test_download_file_serializes_first_request_per_host(mocker):
    client = Client(should_validate_auth=False)
    host = 'example.com'
    url_a = f'http://{host}/a.temp'
    url_b = f'http://{host}/b.temp'

    a_started = threading.Event()
    release_a = threading.Event()
    b_ran_concurrently = threading.Event()

    def fake_fetch(session, url, filename, chunksize, verbose):
        if url == url_a:
            a_started.set()
            release_a.wait(timeout=2)
        elif not release_a.is_set():
            b_ran_concurrently.set()

    mocker.patch.object(client, '_fetch_and_save_file', side_effect=fake_fetch)

    with ThreadPoolExecutor(max_workers=2) as executor:
        future_a = executor.submit(client._download_file, url_a, '', True)
        assert a_started.wait(timeout=2)
        future_b = executor.submit(client._download_file, url_b, '', True)
        time.sleep(0.05)  # give b a chance to (incorrectly) run before a finishes
        release_a.set()
        future_a.result(timeout=2)
        future_b.result(timeout=2)

    assert not b_ran_concurrently.is_set()
    assert host in client._authenticated_hosts


def test_download_all(mocker):
    expected_urls = [
        'http://www.example.com/1',
        'http://www.example.com/2',
        'http://www.example.com/3',
    ]
    expected_file_names = ['1', '2', '3']

    result_urls_mock = mocker.Mock(return_value=expected_urls)
    mocker.patch('harmony.client.Client.result_urls', result_urls_mock)
    mocker.patch(
        'harmony.client.Client._download_file', lambda self, url, a, b: url.split('/')[-1]
    )

    client = Client(should_validate_auth=False)
    actual_file_names = [f.result() for f in client.download_all('abcd-1234')]

    assert actual_file_names == expected_file_names


def test_download_all_names_job_with_no_files(mocker, capsys):
    mocker.patch('harmony.client.Client.result_urls', mocker.Mock(return_value=[]))
    mocker.patch(
        'harmony.client.Client.job_status_message',
        mocker.Mock(return_value=('successful', 'No matching granules found.')),
    )

    client = Client(should_validate_auth=False)
    assert list(client.download_all('abcd-1234')) == []

    stderr = capsys.readouterr().err
    assert 'There is no file to download for job abcd-1234.' in stderr
    assert 'Job abcd-1234 status is successful with message: No matching granules found.' in (
        stderr
    )


def test_download_all_names_failed_job(mocker, capsys):
    mocker.patch(
        'harmony.client.Client.result_urls',
        mocker.Mock(side_effect=ProcessingFailedException('abcd-1234', 'it failed')),
    )

    client = Client(should_validate_auth=False)
    assert list(client.download_all('abcd-1234')) == []

    assert 'Job abcd-1234 status is failed.' in capsys.readouterr().err


def test_download_all_zarr(mocker):
    expected_urls = [
        'http://www.example.com/1',
        'http://www.example.com/2.zarr',
        'http://www.example.com/3',
    ]

    result_urls_mock = mocker.Mock(return_value=expected_urls)
    mocker.patch('harmony.client.Client.result_urls', result_urls_mock)
    mocker.patch(
        'harmony.client.Client._download_file', lambda self, url, a, b: url.split('/')[-1]
    )

    client = Client(should_validate_auth=False)

    with pytest.raises(Exception) as exc_info:
        client.download_all('abcd-1234')
        [f.result() for f in client.download_all('abcd-1234')]
    assert 'The zarr library must be used for zarr files.' in str(exc_info.value)


def test_download_zarr():
    client = Client(should_validate_auth=False)

    with pytest.raises(Exception) as exc_info:
        client.download('https://www.example.com/file1.zarr')
    assert 'The zarr library must be used for zarr files.' in str(exc_info.value)


def side_effect_func_for_download_file(
    url: str, directory: str = '', overwrite: bool = False
) -> str:
    filename = url.split('/')[-1]
    return os.path.join(directory, filename)


# list of links to provide on subsequent calls to _get_json
def extra_links_for_iteration(link_type: str):
    return [
        {
            'href': f'{link_type}://harmony.earthdata.nasa.gov/service-results/fake2.tif',
            'title': '2020_01_15_fake.nc.tif',
            'type': 'image/tiff',
            'rel': 'data',
            'bbox': [-9.95, -8.95, 19.95, 8.95],
            'temporal': {'start': '2020-02-15T00:00:00.000Z', 'end': '2020-02-15T23:59:59.000Z'},
        },
        {
            'href': f'{link_type}://harmony.earthdata.nasa.gov/service-results/fake3.tif',
            'title': '2020_01_15_fake.nc.tif',
            'type': 'image/tiff',
            'rel': 'data',
            'bbox': [-109.95, -18.95, 29.95, 11.95],
            'temporal': {'start': '2020-03-15T00:00:00.000Z', 'end': '2020-03-15T23:59:59.000Z'},
        },
        {
            'href': f'{link_type}://harmony.earthdata.nasa.gov/service-results/fake4.tif',
            'title': '2020_01_15_fake.nc.tif',
            'type': 'image/tiff',
            'rel': 'data',
            'bbox': [-79.95, -38.95, 1.95, 18.95],
            'temporal': {'start': '2020-04-15T00:00:00.000Z', 'end': '2020-04-15T23:59:59.000Z'},
        },
        {
            'href': f'{link_type}://harmony.earthdata.nasa.gov/service-results/fake5.tif',
            'title': '2020_01_15_fake.nc.tif',
            'type': 'image/tiff',
            'rel': 'data',
            'bbox': [-49.95, -28.95, 39.95, 14.95],
            'temporal': {'start': '2020-05-15T00:00:00.000Z', 'end': '2020-05-15T23:59:59.000Z'},
        },
        {
            'href': f'{link_type}://harmony.earthdata.nasa.gov/service-results/fake6.tif',
            'title': '2020_01_15_fake.nc.tif',
            'type': 'image/tiff',
            'rel': 'data',
            'bbox': [-44.95, -21.95, 19.95, 17.95],
            'temporal': {'start': '2020-06-15T00:00:00.000Z', 'end': '2020-06-15T23:59:59.000Z'},
        },
    ]


# this function provides a different value for subsequent calls to _get_json to simulate
# changing status page
def side_effect_for_get_json(extra_links) -> List[str]:
    status_running1 = expected_job('C123', 'abc123')
    status_running1['links'].append(extra_links[0])
    status_running2 = copy.deepcopy(status_running1)
    status_running2['links'].append(extra_links[1])
    status_paused = copy.deepcopy(status_running2)
    status_paused['status'] = 'paused'
    status_paused['links'].append(extra_links[2])
    status_resumed = copy.deepcopy(status_paused)
    status_resumed['links'].append(extra_links[3])
    status_resumed['status'] = 'running'
    status_successful = copy.deepcopy(status_resumed)
    status_successful['links'].append(extra_links[4])
    status_successful['status'] = 'successful'

    return [
        status_running1,
        status_running2,
        status_paused,
        status_resumed,
        status_successful,
        status_successful,
    ]


def test_get_file_name_staged_link():
    # For staged results, the filename should get prefixed with the work item id, to avoid collisions
    client = Client(should_validate_auth=False)
    actual_file_name = client.get_download_filename_from_url(
        'https://harmony.earthdata.nasa.gov/service-results/staging-bucket/a7aee059-7531-4388-86e0-85af1de9c31a/1047412/C1254854453-LARC_CLOUD_merged.nc4'
    )
    assert actual_file_name == '1047412_C1254854453-LARC_CLOUD_merged.nc4'


def test_get_file_name_non_staged_link():
    # In this case, e.g. for a direct download data link, the filename should just be the last part of the URL path
    client = Client(should_validate_auth=False)
    actual_file_name = client.get_download_filename_from_url(
        'https://harmony.earthdata.nasa.gov/service-results/test-data/C1261703151-EEDTEST/ATL08_20181014001049_02350102_006_02.h5'
    )
    assert actual_file_name == 'ATL08_20181014001049_02350102_006_02.h5'


@pytest.mark.parametrize('link_type', [LinkType.http, LinkType.https, LinkType.s3])
def test_iterator(link_type, mocker):
    extra_links = extra_links_for_iteration(link_type.value)
    status_page_json = expected_job('C123', 'abc123')
    status_page_json['status'] = 'successful'
    download_file_mock = mocker.Mock(side_effect=side_effect_func_for_download_file)
    mocker.patch('harmony.client.Client._download_file', download_file_mock)
    get_json_mock = mocker.Mock(side_effect=side_effect_for_get_json(extra_links))
    mocker.patch('harmony.client.Client._get_json', get_json_mock)
    # speed up test by not waiting between polling the status page
    client = Client(should_validate_auth=False, check_interval=0)

    # first iteration in which job state is 'running' and two granules have completed
    iter = client.iterator(status_page_json['jobID'], '/tmp')
    granule_data = next(iter)
    assert granule_data['bbox'] == BBox(-179.95, -89.95, 179.95, 89.95)
    assert granule_data['path'].result() == '/tmp/fake.tif'

    granule_data = next(iter)
    assert granule_data['bbox'] == BBox(*extra_links[0]['bbox'])
    assert granule_data['path'].result() == '/tmp/fake2.tif'

    # job is still running and has another completed granule
    granule_data = next(iter)
    assert granule_data['bbox'] == BBox(*extra_links[1]['bbox'])
    assert granule_data['path'].result() == '/tmp/fake3.tif'

    # job is paused and has another completed granule
    granule_data = next(iter)
    assert granule_data['bbox'] == BBox(*extra_links[2]['bbox'])
    assert granule_data['path'].result() == '/tmp/fake4.tif'

    # once the new granules are downloaded for the paused job the iterator stops
    granule_data = next(iter, None)
    assert granule_data == None

    # need to start a new iterator after resuming
    iter = client.iterator(status_page_json['jobID'], '/tmp')
    # initial granules returned are the same as before (they are not re-downloaded by default)
    granule_data = next(iter)
    assert granule_data['bbox'] == BBox(-179.95, -89.95, 179.95, 89.95)
    assert granule_data['path'].result() == '/tmp/fake.tif'
    granule_data = next(iter)
    assert granule_data['bbox'] == BBox(*extra_links[0]['bbox'])
    assert granule_data['path'].result() == '/tmp/fake2.tif'
    granule_data = next(iter)
    assert granule_data['bbox'] == BBox(*extra_links[1]['bbox'])
    assert granule_data['path'].result() == '/tmp/fake3.tif'
    granule_data = next(iter)
    assert granule_data['bbox'] == BBox(*extra_links[2]['bbox'])
    assert granule_data['path'].result() == '/tmp/fake4.tif'

    # job is running and has another completed granule
    granule_data = next(iter)
    assert granule_data['bbox'] == BBox(*extra_links[3]['bbox'])
    assert granule_data['path'].result() == '/tmp/fake5.tif'

    # job has succeeded and has another completed granule
    granule_data = next(iter)
    assert granule_data['bbox'] == BBox(*extra_links[4]['bbox'])
    assert granule_data['path'].result() == '/tmp/fake6.tif'

    # iterator completes after job is in a final state and there are no new granules
    granule_data = next(iter, None)
    assert granule_data == None


# this function provides a different value for subsequent calls to _get_json to simulate
# changing status page - in this case the status changes from 'running' to 'failed'
def side_effect_for_get_json_failed_job(extra_links) -> List[dict]:
    status_running = expected_job('C123', 'foo123')
    status_running['links'].append(extra_links[0])
    status_failed = copy.deepcopy(status_running)
    status_failed['status'] = 'failed'
    status_failed['message'] = 'Job failed'

    return [status_running, status_failed]


@pytest.mark.parametrize('link_type', [LinkType.http, LinkType.https, LinkType.s3])
def test_iterator_failed_job(link_type, mocker):
    # test with two successful work items followed by a failed job
    extra_links = extra_links_for_iteration(link_type.value)
    download_file_mock = mocker.Mock(side_effect=side_effect_func_for_download_file)
    mocker.patch('harmony.client.Client._download_file', download_file_mock)
    get_json_mock = mocker.Mock(
        side_effect=side_effect_for_get_json_failed_job(extra_links=extra_links)
    )
    mocker.patch('harmony.client.Client._get_json', get_json_mock)
    client = Client(should_validate_auth=False, check_interval=0)

    iter = client.iterator('foo123', '/tmp')
    granule_data = next(iter)
    assert granule_data['bbox'] == BBox(-179.95, -89.95, 179.95, 89.95)
    assert granule_data['path'].result() == '/tmp/fake.tif'

    granule_data = next(iter)
    assert granule_data['bbox'] == BBox(*extra_links[0]['bbox'])
    assert granule_data['path'].result() == '/tmp/fake2.tif'

    with pytest.raises(Exception) as exc_info:
        granule_data = next(iter)
    assert str(exc_info.value) == 'Job failed'


def side_effect_func_for_get_json_with_error(url: str):
    raise Exception('something bad happened')


def test_iterator_retry(mocker):
    os.environ['GET_JSON_RETRY_SLEEP'] = '0'
    os.environ['GET_JSON_RETRY_LIMIT'] = '2'
    get_json_mock = mocker.Mock(side_effect=side_effect_func_for_get_json_with_error)
    mocker.patch('harmony.client.Client._get_json', get_json_mock)
    client = Client(should_validate_auth=False)

    # first iteration in which job state is 'running' and two granules have completed
    iter = client.iterator('foo', '/tmp')
    with pytest.raises(Exception) as exc_info:
        next(iter)
    assert str(exc_info.value) == 'Failed to get or parse job status page'
    assert get_json_mock.call_count == 2


@pytest.mark.parametrize('link_type', [LinkType.http, LinkType.https, LinkType.s3])
def test_stac_catalog_url(link_type, mocker):
    job_id = '1234'
    collection = Collection(id='C1940468263-POCLOUD')
    expected_json = expected_job(collection.id, job_id)
    result_json_mock = mocker.Mock(return_value=expected_json)
    mocker.patch('harmony.client.Client.result_json', result_json_mock)

    expected_stac_catalog_url = (
        f'https://harmony.earthdata.nasa.gov/stac/{job_id}/?linktype={link_type.value}'
    )

    client = Client(should_validate_auth=False)
    actual_stac_catalog_url = client.stac_catalog_url(job_id, link_type=link_type)

    assert actual_stac_catalog_url == expected_stac_catalog_url


@responses.activate
def test_read_text(mocker):
    url = 'http://www.example.com/1234'
    expected_text = '5678'
    responses.add(responses.GET, url, status=200, body=expected_text)

    client = Client(should_validate_auth=False)
    actual_text = client.read_text(url)

    assert actual_text == expected_text


@responses.activate
def test_handle_error_response_with_description_key():
    job_id = '3141592653-abcd-1234'
    collection = Collection(id='C1940468263-POCLOUD')
    request = Request(collection=collection, spatial=BBox(-107, 40, -105, 42))
    error = {'code': 'harmony.ServerError', 'description': 'Error: Harmony had an internal issue.'}
    responses.add(responses.POST, expected_submit_url(collection.id), status=500, json=error)
    responses.add(responses.GET, expected_status_url(job_id), status=500, json=error)
    with pytest.raises(Exception) as e:
        Client(should_validate_auth=False).submit(request)
    assert str(e.value) == f"('Internal Server Error', '{error['description']}')"

    with pytest.raises(Exception) as e:
        Client(should_validate_auth=False).status(job_id)
    assert str(e.value) == f"('Internal Server Error', '{error['description']}')"

    with pytest.raises(Exception) as e:
        Client(should_validate_auth=False).progress(job_id)
    assert str(e.value) == f"('Internal Server Error', '{error['description']}')"
    assert len(responses.calls) == 18  # (6 + 6 + 6): submit, status, and progress all retry


@responses.activate
def test_handle_error_response_no_description_key():
    job_id = '3141592653-abcd-1234'
    collection = Collection(id='C1940468263-POCLOUD')
    request = Request(collection=collection, spatial=BBox(-107, 40, -105, 42))
    error = {'unrecognizable_key': 'Some information.'}
    responses.add(responses.POST, expected_submit_url(collection.id), status=500, json=error)
    responses.add(responses.GET, expected_status_url(job_id), status=500, json=error)
    with pytest.raises(Exception) as e:
        Client(should_validate_auth=False).submit(request)
    assert '500 Server Error: Internal Server Error for url' in str(e.value)

    with pytest.raises(Exception) as e:
        Client(should_validate_auth=False).status(job_id)
    assert '500 Server Error: Internal Server Error for url' in str(e.value)

    with pytest.raises(Exception) as e:
        Client(should_validate_auth=False).progress(job_id)
    assert '500 Server Error: Internal Server Error for url' in str(e.value)
    # Check retries
    assert len(responses.calls) == 18  # (6 + 6 + 6): submit, status, and progress all retry


@responses.activate
def test_handle_error_response_no_json():
    job_id = '3141592653-abcd-1234'
    collection = Collection(id='C1940468263-POCLOUD')
    request = Request(collection=collection, spatial=BBox(-107, 40, -105, 42))
    responses.add(responses.POST, expected_submit_url(collection.id), status=500, body='error')
    responses.add(responses.GET, expected_status_url(job_id), status=500, body='error')
    with pytest.raises(Exception) as e:
        Client(should_validate_auth=False).submit(request)
    assert '500 Server Error: Internal Server Error for url' in str(e.value)

    with pytest.raises(Exception) as e:
        Client(should_validate_auth=False).status(job_id)
    assert '500 Server Error: Internal Server Error for url' in str(e.value)

    with pytest.raises(Exception) as e:
        Client(should_validate_auth=False).progress(job_id)
    assert '500 Server Error: Internal Server Error for url' in str(e.value)
    # Check retries
    assert len(responses.calls) == 18  # (6 + 6 + 6): submit, status, and progress all retry


@responses.activate
def test_handle_error_response_invalid_json():
    job_id = '3141592653-abcd-1234'
    collection = Collection(id='C1940468263-POCLOUD')
    request = Request(collection=collection, spatial=BBox(-107, 40, -105, 42))
    responses.add(responses.POST, expected_submit_url(collection.id), status=500, json='error')
    responses.add(responses.GET, expected_status_url(job_id), status=500, json='error')
    with pytest.raises(Exception) as e:
        Client(should_validate_auth=False).submit(request)
    assert '500 Server Error: Internal Server Error for url' in str(e.value)

    with pytest.raises(Exception) as e:
        Client(should_validate_auth=False).status(job_id)
    assert '500 Server Error: Internal Server Error for url' in str(e.value)

    with pytest.raises(Exception) as e:
        Client(should_validate_auth=False).progress(job_id)
    assert '500 Server Error: Internal Server Error for url' in str(e.value)
    # Check retries
    assert len(responses.calls) == 18  # (6 + 6 + 6): submit, status, and progress all retry


@responses.activate
def test_submit_raises_helpful_auth_error_on_empty_response():
    """When the server returns 200 with HTML body that looks like EDL auth redirect,
    the user should see a clear message about .netrc credentials rather than
    a raw JSONDecodeError."""
    collection = Collection(id='C1940468263-POCLOUD')
    request = Request(collection=collection, spatial=BBox(-107, 40, -105, 42))
    responses.add(
        responses.POST,
        expected_submit_url(collection.id),
        status=200,
        body=b'something with Earthdata Login in it.',
        content_type='text/html',
    )
    with pytest.raises(Exception) as exc_info:
        Client(should_validate_auth=False).submit(request)
    error_msg = str(exc_info.value)
    assert 'Harmony returned a non-JSON' in error_msg
    assert 'netrc' in error_msg
    assert 'urs.earthdata.nasa.gov' in error_msg


@responses.activate
def test_submit_raises_helpful_non_auth_error_on_empty_response():
    """When the server returns 200 with an HTML body that is not an earthdata
    login request the user should see a clear message that does not include
    information on how to set up earthdata login rather than a raw
    JSONDecodeError.
    """
    collection = Collection(id='C1940468263-POCLOUD')
    request = Request(collection=collection, spatial=BBox(-107, 40, -105, 42))
    responses.add(
        responses.POST,
        expected_submit_url(collection.id),
        status=200,
        body=b'something that is not a login.',
        content_type='text/html',
    )

    with pytest.raises(Exception) as exc_info:
        Client(should_validate_auth=False).submit(request)
    error_msg = str(exc_info.value)
    assert 'Harmony returned a non-JSON' in error_msg
    assert 'netrc' not in error_msg
    assert 'urs.earthdata.nasa.gov' not in error_msg


@responses.activate
def test_handle_non_transient_error_no_retry():
    job_id = '89733-badc-1324'
    collection = Collection(id='F229040468263-STRP')
    request = Request(collection=collection, spatial=BBox(-107, 40, -105, 42))
    responses.add(
        responses.POST,
        expected_submit_url(collection.id),
        status=200,
        json=expected_job(collection.id, 'abcd-1234'),
    )
    responses.add(responses.GET, expected_status_url(job_id), status=431, json='no-retry error')

    Client(should_validate_auth=False).submit(request)

    with pytest.raises(Exception) as e:
        Client(should_validate_auth=False).status(job_id)
    assert '431 Client Error: Request Header Fields Too Large for url' in str(e.value)

    # Check no retries
    assert len(responses.calls) == 2


@responses.activate(registry=registries.OrderedRegistry)
def test_handle_transient_error_responses():
    job_id = '3141592653-acbd-1234'
    collection = Collection(id='C1342468263-ANYTHING')
    request = Request(collection=collection, spatial=BBox(-107, 40, -105, 42))
    responses.add(
        responses.POST,
        expected_submit_url(collection.id),
        status=200,
        json=expected_job(collection.id, 'abcd-1234'),
    )
    first_success = responses.add(
        responses.GET,
        expected_status_url(job_id),
        status=200,
        json=expected_job(collection.id, job_id),
    )
    first_retry = responses.add(
        responses.GET, expected_status_url(job_id), status=502, json='error'
    )
    second_retry = responses.add(
        responses.GET, expected_status_url(job_id), status=502, json='error'
    )
    last_success = responses.add(
        responses.GET,
        expected_status_url(job_id),
        status=200,
        json=expected_job(collection.id, job_id),
    )

    Client(should_validate_auth=False).submit(request)
    Client(should_validate_auth=False).status(job_id)
    Client(should_validate_auth=False).status(job_id)

    assert first_success.call_count == 1
    assert first_retry.call_count == 1
    assert second_retry.call_count == 1
    assert last_success.call_count == 1


def test_session_retry_configuration():
    """The shared retry policy should allow up to 5 retries, cap any single
    wait at 5 seconds, apply jitter, and cover both GET and POST (submit,
    submit_batch, and job-status polling all rely on this)."""
    client = Client(should_validate_auth=False)
    adapter = client._session().get_adapter('https://harmony.earthdata.nasa.gov')
    retry = adapter.max_retries

    assert retry.total == 5
    assert retry.backoff_max == 5
    assert retry.backoff_jitter > 0
    assert retry.raise_on_status is False
    assert 'GET' in retry.allowed_methods
    assert 'POST' in retry.allowed_methods
    assert all(status in retry.status_forcelist for status in (500, 502, 503, 504, 599))


def test_retry_backoff_never_exceeds_five_seconds():
    """Even with exponential growth and jitter, no single retry should wait
    longer than 5 seconds, no matter how many retries have already happened."""
    retry = Client(should_validate_auth=False)._session().get_adapter(
        'https://harmony.earthdata.nasa.gov'
    ).max_retries

    # total=5 means at most 5 increments are possible before retries are exhausted
    for _ in range(5):
        retry = retry.increment(
            method='POST',
            url='https://harmony.earthdata.nasa.gov/jobs/status',
            error=requests.exceptions.ConnectionError('boom'),
        )
        assert 0 <= retry.get_backoff_time() <= 5


def test_retry_configuration_permits_connection_error_retry_for_post():
    """Connection errors must be retryable for POST requests (submit,
    submit_batch, and batch job-status polling all issue POSTs), not just the
    GET-based endpoints that were retried before this change."""
    retry = Client(should_validate_auth=False)._session().get_adapter(
        'https://harmony.earthdata.nasa.gov'
    ).max_retries

    retried = retry.increment(
        method='POST',
        url='https://harmony.earthdata.nasa.gov/jobs/status',
        error=requests.exceptions.ConnectionError('Connection refused'),
    )

    assert retried.total == retry.total - 1


@responses.activate(registry=registries.OrderedRegistry)
def test_submit_retries_on_5xx_then_succeeds():
    collection = Collection(id='C1342468263-ANYTHING')
    request = Request(collection=collection, spatial=BBox(-107, 40, -105, 42))
    job_id = 'abcd-1234'

    for _ in range(3):
        responses.add(
            responses.POST, expected_submit_url(collection.id), status=503, json='error'
        )
    responses.add(
        responses.POST,
        expected_submit_url(collection.id),
        status=200,
        json=expected_job(collection.id, job_id),
    )

    actual_job_id = Client(should_validate_auth=False).submit(request)

    assert actual_job_id == job_id
    assert len(responses.calls) == 4


@responses.activate(registry=registries.OrderedRegistry)
def test_submit_exhausts_retries_and_raises():
    collection = Collection(id='C1342468263-ANYTHING')
    request = Request(collection=collection, spatial=BBox(-107, 40, -105, 42))

    # total=5 retries means 6 total attempts before giving up
    for _ in range(6):
        responses.add(
            responses.POST, expected_submit_url(collection.id), status=502, json='error'
        )

    with pytest.raises(Exception) as e:
        Client(should_validate_auth=False).submit(request)

    assert '502 Server Error' in str(e.value)
    assert len(responses.calls) == 6


@responses.activate(registry=registries.OrderedRegistry)
def test_poll_job_statuses_retries_on_5xx_then_succeeds():
    job_ids = ['job-1', 'job-2']
    exp_body = {
        'jobStatuses': [
            {'jobID': 'job-1', 'status': 'running', 'progress': 42},
            {'jobID': 'job-2', 'status': 'successful', 'progress': 100},
        ],
        'notFoundJobIDs': [],
    }

    for _ in range(2):
        responses.add(
            responses.POST, expected_job_status_batch_url(), status=504, json='error'
        )
    responses.add(
        responses.POST, expected_job_status_batch_url(), status=200, json=exp_body
    )

    statuses = Client(should_validate_auth=False)._poll_job_statuses(job_ids)

    assert statuses['job-1']['status'] == 'running'
    assert statuses['job-2']['status'] == 'successful'
    assert len(responses.calls) == 3


def test_request_as_curl_get():
    collection = Collection(id='C1940468263-POCLOUD')
    request = Request(collection=collection, spatial=BBox(-107, 40, -105, 42))

    curl_command = Client(should_validate_auth=False).request_as_curl(request)
    assert (
        f'https://harmony.earthdata.nasa.gov/{collection.id}'
        f'/ogc-api-coverages/1.0.0/collections/parameter_vars/coverage/rangeset' in curl_command
    )
    assert '-X POST' in curl_command


def test_request_as_curl_post(examples_dir):
    collection = Collection(id='C1940468263-POCLOUD')
    request = Request(
        collection=collection,
        shape=os.path.join(examples_dir, 'asf_example.json'),
        spatial=BBox(-107, 40, -105, 42),
    )

    curl_command = Client(should_validate_auth=False).request_as_curl(request)
    assert (
        f'https://harmony.earthdata.nasa.gov/{collection.id}'
        f'/ogc-api-coverages/1.0.0/collections/parameter_vars/coverage/rangeset' in curl_command
    )
    assert '-X POST' in curl_command


def test_request_as_url():
    collection = Collection(id='C1940468263-POCLOUD')
    request = Request(collection=collection, spatial=BBox(-107, 40, -105, 42))

    url = Client(should_validate_auth=False).request_as_url(request)
    assert (
        url
        == f'https://harmony.earthdata.nasa.gov/C1940468263-POCLOUD/ogc-api-coverages/1.0.0/collections/parameter_vars/coverage/rangeset?forceAsync=true&subset=lat%2840%3A42%29&subset=lon%28-107%3A-105%29&label={DEFAULT_JOB_LABEL}&variable=all'
    )


def test_request_with_shapefile_as_url(examples_dir):
    collection = Collection(id='C1940468263-POCLOUD')
    request = Request(
        collection=collection,
        shape=os.path.join(examples_dir, 'asf_example.json'),
        spatial=BBox(-107, 40, -105, 42),
    )

    with pytest.raises(Exception) as e:
        Client(should_validate_auth=False).request_as_url(request)
    assert str(e.value) == 'Cannot include shapefile as URL query parameter'


@responses.activate
def test_collection_capabilities():
    collection_id = 'C1940468263-POCLOUD'
    params = {'collection_id': collection_id}
    request = CapabilitiesRequest(collection_id=collection_id)
    responses.add(
        responses.GET,
        expected_capabilities_url(params),
        status=200,
        json=expected_capabilities(collection_id),
    )

    result = Client(should_validate_auth=False).submit(request)

    assert len(responses.calls) == 1
    assert responses.calls[0].request is not None
    assert responses.calls[0].request.url == expected_capabilities_url(params)
    assert result['conceptId'] == collection_id
    assert 'services' in result.keys()
    assert result['capabilitiesVersion'] == '2'


@responses.activate
def test_collection_capabilities_with_version():
    collection_id = 'C1940468263-POCLOUD'
    capabilitiesVersion = '2'
    params = {'collection_id': collection_id, 'capabilities_version': capabilitiesVersion}
    request = CapabilitiesRequest(
        collection_id=collection_id, capabilities_version=capabilitiesVersion
    )
    responses.add(
        responses.GET,
        expected_capabilities_url(params),
        status=200,
        json=expected_capabilities(collection_id),
    )

    result = Client(should_validate_auth=False).submit(request)

    assert len(responses.calls) == 1
    assert responses.calls[0].request is not None
    assert responses.calls[0].request.url == expected_capabilities_url(params)
    assert result['conceptId'] == collection_id
    assert 'services' in result.keys()
    assert result['capabilitiesVersion'] == capabilitiesVersion


@responses.activate
def test_collection_capabilities_shortname():
    collection_id = 'C1940468263-POCLOUD'
    short_name = 'SMAP_RSS_L3_SSS_SMI_8DAY-RUNNINGMEAN_V4'
    params = {'short_name': short_name}
    request = CapabilitiesRequest(short_name=short_name)
    responses.add(
        responses.GET,
        expected_capabilities_url(params),
        status=200,
        json=expected_capabilities(collection_id),
    )

    result = Client(should_validate_auth=False).submit(request)

    assert len(responses.calls) == 1
    assert responses.calls[0].request is not None
    assert responses.calls[0].request.url == expected_capabilities_url(params)
    assert result['conceptId'] == collection_id
    assert result['shortName'] == short_name
    assert 'services' in result.keys()
    assert result['capabilitiesVersion'] == '2'


@responses.activate
def test_collection_capabilities_with_shortname_version():
    collection_id = 'C1940468263-POCLOUD'
    short_name = 'SMAP_RSS_L3_SSS_SMI_8DAY-RUNNINGMEAN_V4'
    capabilitiesVersion = '2'
    params = {'short_name': short_name, 'capabilities_version': capabilitiesVersion}
    request = CapabilitiesRequest(short_name=short_name, capabilities_version=capabilitiesVersion)
    responses.add(
        responses.GET,
        expected_capabilities_url(params),
        status=200,
        json=expected_capabilities(collection_id),
    )

    result = Client(should_validate_auth=False).submit(request)

    assert len(responses.calls) == 1
    assert responses.calls[0].request is not None
    assert responses.calls[0].request.url == expected_capabilities_url(params)
    assert result['conceptId'] == collection_id
    assert result['shortName'] == short_name
    assert 'services' in result.keys()
    assert result['capabilitiesVersion'] == capabilitiesVersion


@responses.activate
def test_add_labels_on_jobs():
    request = AddLabelsRequest(
        labels=['foo', 'bar'],
        job_ids=['job_1', 'job_2'],
    )

    expected_url = (
        'https://harmony.earthdata.nasa.gov/labels?label=foo&label=bar&jobID=job_1&jobID=job_2'
    )
    expected_result = {'labels': ['foo', 'bar']}

    responses.add(
        responses.PUT,
        expected_url,
        status=200,
        json=expected_result,
    )

    result = Client(should_validate_auth=False).submit(request)

    assert len(responses.calls) == 1
    assert responses.calls[0].request.method == 'PUT'
    assert responses.calls[0].request.url == expected_url
    assert result == expected_result


@responses.activate
def test_delete_labels_on_jobs():
    request = DeleteLabelsRequest(
        labels=['foo', 'bar'],
        job_ids=['job_1', 'job_2'],
    )

    expected_url = (
        'https://harmony.earthdata.nasa.gov/labels?label=foo&label=bar&jobID=job_1&jobID=job_2'
    )

    responses.add(
        responses.DELETE,
        expected_url,
        status=204,
    )

    result = Client(should_validate_auth=False).submit(request)

    assert len(responses.calls) == 1
    assert responses.calls[0].request.method == 'DELETE'
    assert responses.calls[0].request.url == expected_url
    assert result == None


@responses.activate
def test_get_jobs():
    request = JobsRequest()

    expected_url = 'https://harmony.earthdata.nasa.gov/jobs'
    # dummy result
    expected_result = {'count': 1, 'jobs': [{'username': 'user1', 'status': 'successful'}]}

    responses.add(
        responses.GET,
        expected_url,
        status=200,
        json=expected_result,
    )

    result = Client(should_validate_auth=False).submit(request)

    assert len(responses.calls) == 1
    assert responses.calls[0].request.method == 'GET'
    assert responses.calls[0].request.url == expected_url
    assert result == expected_result


@responses.activate
def test_get_job_steps():
    job_id = 'jobs-uuid'
    request = StepsRequest(job_id=job_id)

    # dummy result
    expected_result = {'steps': [{'stepIndex': 1, 'status': 'successful'}]}

    responses.add(
        responses.GET,
        expected_steps_url(job_id),
        status=200,
        json=expected_result,
    )

    result = Client(should_validate_auth=False).submit(request)

    assert len(responses.calls) == 1
    assert responses.calls[0].request.method == 'GET'
    assert responses.calls[0].request.url == expected_steps_url(job_id)
    assert result == expected_result


@responses.activate
def test_get_job_steps_with_filters():
    job_id = 'jobs-uuid'
    request = StepsRequest(
        job_id=job_id,
        step=2,
        status=['successful', 'running'],
        work_item=[1, 2],
        limit=5,
        resolve_files=True,
        wi_limit=10,
    )

    expected_url = (
        f'{expected_steps_url(job_id)}?step=2&status=successful&status=running'
        f'&workItem=1%2C2&limit=5&resolveFiles=true&wiLimit=10'
    )
    expected_result = {'steps': [{'stepIndex': 2, 'status': 'running'}]}

    responses.add(
        responses.GET,
        expected_url,
        status=200,
        json=expected_result,
    )

    result = Client(should_validate_auth=False).submit(request)

    assert len(responses.calls) == 1
    assert responses.calls[0].request.method == 'GET'
    assert responses.calls[0].request.url == expected_url
    assert result == expected_result


@responses.activate
def test_get_job_steps_with_dynamic_page_params():
    job_id = 'jobs-uuid'
    request = StepsRequest(
        job_id=job_id,
        step_pages={2: 3},
        work_item_input_pages={985: 2},
        work_item_output_pages={985: 4},
    )

    expected_url = (
        f'{expected_steps_url(job_id)}?step2page=3&workItem985inputPage=2&workItem985outputPage=4'
    )
    expected_result = {'steps': [{'stepIndex': 2, 'status': 'successful'}]}

    responses.add(
        responses.GET,
        expected_url,
        status=200,
        json=expected_result,
    )

    result = Client(should_validate_auth=False).submit(request)

    assert len(responses.calls) == 1
    assert responses.calls[0].request.method == 'GET'
    assert responses.calls[0].request.url == expected_url
    assert result == expected_result


@responses.activate
def test_get_job_steps_resolve_files_without_work_item():
    request = StepsRequest(job_id='jobs-uuid', resolve_files=True)

    with pytest.raises(Exception) as e:
        Client(should_validate_auth=False).submit(request)

    assert str(e.value) == (
        'Cannot submit the request due to the following errors: '
        '[resolve_files requires a work_item filter for StepsRequest]'
    )
    assert len(responses.calls) == 0


def _resolved_steps_response(job_id, input_files, output_files, work_item_id=985):
    return {
        'jobID': job_id,
        'steps': [
            {
                'serviceID': 'service-name:latest',
                'stepIndex': 1,
                'workItems': [
                    {
                        'id': work_item_id,
                        'status': 'successful',
                        'inputFiles': input_files,
                        'outputFiles': output_files,
                    }
                ],
            }
        ],
    }


@responses.activate
def test_download_intermediate_files_downloads_inputs_and_outputs(tmp_path):
    job_id = 'jobs-uuid'
    input_url = 'http://example.com/input1.nc'
    output_url = 'http://example.com/output1.nc'
    resolved = _resolved_steps_response(job_id, [input_url], [output_url])

    responses.add(responses.GET, expected_steps_url(job_id), status=200, json=resolved)
    responses.add(responses.GET, input_url, body=b'input-data', stream=True)
    responses.add(responses.GET, output_url, body=b'output-data', stream=True)

    client = Client(should_validate_auth=False)
    futures = list(
        client.download_intermediate_files(job_id, work_items=[985], directory=str(tmp_path))
    )
    paths = sorted(f.result() for f in futures)

    assert paths == [
        os.path.join(str(tmp_path), 'input1.nc'),
        os.path.join(str(tmp_path), 'output1.nc'),
    ]
    assert (tmp_path / 'input1.nc').read_bytes() == b'input-data'
    assert (tmp_path / 'output1.nc').read_bytes() == b'output-data'
    # The steps endpoint is resolved with the work item filter.
    steps_url = responses.calls[0].request.url
    assert 'resolveFiles=true' in steps_url
    assert 'workItem=985' in steps_url


@responses.activate
def test_download_intermediate_files_inputs_only(tmp_path):
    job_id = 'jobs-uuid'
    input_url = 'http://example.com/input1.nc'
    output_url = 'http://example.com/output1.nc'
    resolved = _resolved_steps_response(job_id, [input_url], [output_url])

    responses.add(responses.GET, expected_steps_url(job_id), status=200, json=resolved)
    responses.add(responses.GET, input_url, body=b'input-data', stream=True)

    client = Client(should_validate_auth=False)
    futures = list(
        client.download_intermediate_files(
            job_id, work_items=[985], include_outputs=False, directory=str(tmp_path)
        )
    )
    paths = [f.result() for f in futures]

    assert paths == [os.path.join(str(tmp_path), 'input1.nc')]


def test_download_intermediate_files_caps_at_50(mocker, capsys):
    client = Client(should_validate_auth=False)
    input_files = [f'http://example.com/f{i}.nc' for i in range(60)]
    resolved = _resolved_steps_response('jobs-uuid', input_files, [])
    mocker.patch.object(client, 'submit', return_value=resolved)
    download_mock = mocker.patch.object(client, 'download', side_effect=lambda u, d, o: u)

    results = list(client.download_intermediate_files('jobs-uuid', work_items=[985]))

    assert len(results) == 50
    assert download_mock.call_count == 50
    assert 'Found 60 intermediate files' in capsys.readouterr().err


def test_download_intermediate_files_skips_private_and_dedups(mocker):
    client = Client(should_validate_auth=False)
    files = [
        'http://example.com/a.nc',
        '<private file location>',
        'http://example.com/a.nc',
        'http://example.com/b.nc',
    ]
    resolved = _resolved_steps_response('jobs-uuid', files, [])
    mocker.patch.object(client, 'submit', return_value=resolved)
    mocker.patch.object(client, 'download', side_effect=lambda u, d, o: u)

    results = list(client.download_intermediate_files('jobs-uuid', work_items=[985]))

    assert results == ['http://example.com/a.nc', 'http://example.com/b.nc']


def test_download_intermediate_files_requires_a_file_type():
    client = Client(should_validate_auth=False)
    with pytest.raises(ValueError):
        list(
            client.download_intermediate_files(
                'jobs-uuid', work_items=[985], include_inputs=False, include_outputs=False
            )
        )


def test_download_intermediate_files_requires_work_items():
    client = Client(should_validate_auth=False)
    with pytest.raises(ValueError):
        list(client.download_intermediate_files('jobs-uuid', work_items=[]))


def test_submit_batch(mocker):
    client = Client(should_validate_auth=False)
    requests = [mocker.Mock(name=f'request-{i}') for i in range(3)]
    job_ids_by_request = {id(r): f'job-{i}' for i, r in enumerate(requests)}
    submit_mock = mocker.patch.object(
        client, 'submit', side_effect=lambda r: job_ids_by_request[id(r)]
    )

    result = client.submit_batch(requests)

    assert result == ['job-0', 'job-1', 'job-2']
    assert submit_mock.call_count == 3
    for r in requests:
        submit_mock.assert_any_call(r)


def test_submit_batch_keeps_job_ids_when_requests_fail(mocker):
    client = Client(should_validate_auth=False)
    errors_by_request = {
        'no-granules-request': Exception('Bad Request', 'Error: No matching granules found.'),
        'invalid-request': Exception('Cannot submit the request'),
    }

    def fake_submit(request):
        if request in errors_by_request:
            raise errors_by_request[request]
        return f'job-for-{request}'

    mocker.patch.object(client, 'submit', side_effect=fake_submit)

    with pytest.raises(BatchSubmissionException) as exc_info:
        client.submit_batch(['a', 'no-granules-request', 'b', 'invalid-request'])

    e = exc_info.value
    assert e.results == ['job-for-a', None, 'job-for-b', None]
    assert e.job_ids == ['job-for-a', 'job-for-b']
    assert e.errors == {
        1: errors_by_request['no-granules-request'],
        3: errors_by_request['invalid-request'],
    }
    assert e.__cause__ is errors_by_request['no-granules-request']
    assert str(e).startswith('2 of 4 requests in the batch failed to submit: request 1: ')
    assert 'No matching granules found.' in str(e)
    assert 'request 3: Cannot submit the request' in str(e)


def test_submit_batch_exception_is_caught_by_except_exception(mocker):
    client = Client(should_validate_auth=False)
    mocker.patch.object(client, 'submit', side_effect=Exception('submission failed'))

    with pytest.raises(Exception, match='submission failed'):
        client.submit_batch(['bad-request'])


def test_submit_batch_waits_for_every_submission_before_raising(mocker):
    client = Client(should_validate_auth=False)

    def fake_submit(request):
        if request == 'bad-request':
            raise Exception('submission failed')
        time.sleep(0.2)
        return 'job-slow'

    submit_mock = mocker.patch.object(client, 'submit', side_effect=fake_submit)

    with pytest.raises(BatchSubmissionException) as exc_info:
        client.submit_batch(['bad-request', 'slow-request'])

    assert exc_info.value.results == [None, 'job-slow']
    assert exc_info.value.job_ids == ['job-slow']
    assert submit_mock.call_count == 2


def test_wait_for_batch(mocker):
    client = Client(should_validate_auth=False)
    job_statuses = {
        'job-1': {'status': 'successful', 'progress': 100},
        'job-2': {'status': 'failed', 'progress': 100},
        'job-3': {'status': 'canceled', 'progress': 100},
        'job-4': {'status': 'successful', 'progress': 100},
    }
    poll_mock = mocker.patch.object(
        client,
        '_poll_job_statuses',
        side_effect=lambda job_ids: {j: job_statuses[j] for j in job_ids},
    )

    result = client.wait_for_batch(list(job_statuses.keys()))

    assert result.job_ids['successful'] == ['job-1', 'job-4']
    assert result.job_ids['failed'] == ['job-2']
    assert result.job_ids['canceled'] == ['job-3']
    assert result.job_ids['paused'] == []
    assert result.job_ids['complete_with_errors'] == []
    assert result.counts == {
        'successful': 2,
        'failed': 1,
        'canceled': 1,
        'paused': 0,
        'complete_with_errors': 0,
    }
    # Statuses that never showed up in this batch still default rather than raising.
    assert result.job_ids['some_future_status'] == []
    assert result.counts['some_future_status'] == 0
    # All jobs finish in a single round, so this is a single batch call, not one per job.
    poll_mock.assert_called_once_with(list(job_statuses.keys()))


def test_wait_for_batch_polls_until_terminal(mocker):
    client = Client(should_validate_auth=False)
    status_sequence = iter(
        [
            {'job-1': {'status': 'running', 'progress': 50}},
            {'job-1': {'status': 'successful', 'progress': 100}},
        ]
    )
    sleep_mock = mocker.patch('harmony.client.time.sleep')
    poll_mock = mocker.patch.object(
        client, '_poll_job_statuses', side_effect=lambda job_ids: next(status_sequence)
    )

    result = client.wait_for_batch(['job-1'])

    assert result.job_ids['successful'] == ['job-1']
    assert result.counts['successful'] == 1
    assert poll_mock.call_count == 2
    sleep_mock.assert_called_once_with(client.check_interval)


def test_wait_for_batch_with_show_progress(mocker):
    client = Client(should_validate_auth=False)
    job_statuses = {
        'job-1': {'status': 'successful', 'progress': 100},
        'job-2': {'status': 'successful', 'progress': 100},
    }
    poll_mock = mocker.patch.object(
        client,
        '_poll_job_statuses',
        side_effect=lambda job_ids: {j: job_statuses[j] for j in job_ids},
    )

    progressbar_mock = mocker.Mock()
    progressbar_mock.__enter__ = lambda _: progressbar_mock
    progressbar_mock.__exit__ = lambda a, b, d, c: None
    mocker.patch('harmony.client.progressbar.ProgressBar', return_value=progressbar_mock)

    result = client.wait_for_batch(list(job_statuses.keys()), show_progress=True)

    poll_mock.assert_called_once_with(['job-1', 'job-2'])
    assert sorted(result.job_ids['successful']) == ['job-1', 'job-2']
    assert result.job_ids['failed'] == []
    progressbar_mock.update.assert_any_call(2)


def test_download_batch(mocker):
    client = Client(should_validate_auth=False)
    fake_results = {
        'job-1': ['/tmp/file1', '/tmp/file2'],
        'job-2': ['/tmp/file3'],
    }
    mocker.patch.object(
        client,
        'download_all',
        side_effect=lambda job_id, directory='', overwrite=False: iter(fake_results[job_id]),
    )

    results = client.download_batch(list(fake_results.keys()))

    assert results == fake_results


def test_download_batch_passes_directory_and_overwrite(mocker):
    client = Client(should_validate_auth=False)
    download_all_mock = mocker.patch.object(client, 'download_all', return_value=iter([]))

    client.download_batch(['job-1'], directory='/tmp', overwrite=True)

    download_all_mock.assert_called_once_with('job-1', '/tmp', True)


def test_download_batch_empty_results_for_failed_job(mocker):
    client = Client(should_validate_auth=False)
    mocker.patch.object(client, 'download_all', return_value=iter([]))

    results = client.download_batch(['failed-job'])

    assert results == {'failed-job': []}


def test_download_batch_mixed_statuses_and_no_outputs(mocker):
    # Callers shouldn't have to filter job_ids by status first -- jobs with no output
    # files, regardless of why (failed, canceled, or simply succeeded with nothing to
    # return), should just come back as an empty list alongside jobs that do have files.
    client = Client(should_validate_auth=False)
    fake_results = {
        'successful-with-files': ['/tmp/file1', '/tmp/file2'],
        'successful-no-files': [],
        'failed-job': [],
        'canceled-job': [],
    }
    mocker.patch.object(
        client,
        'download_all',
        side_effect=lambda job_id, directory='', overwrite=False: iter(fake_results[job_id]),
    )

    results = client.download_batch(list(fake_results.keys()))

    assert results == fake_results


def mock_download_all_writing_files(mocker, client, outputs_by_job_id):
    """Mocks ``download_all`` to write each job's outputs, given as a list of
    (filename, contents) pairs, into the requested directory."""

    def fake_download_all(job_id, directory='', overwrite=False):
        for name, contents in outputs_by_job_id[job_id]:
            filename = os.path.join(directory, name)
            with open(filename, 'w') as f:
                f.write(contents)
            future = Future()
            future.set_result(filename)
            yield future

    return mocker.patch.object(client, 'download_all', side_effect=fake_download_all)


def test_download_batch_combine_csv(mocker, tmp_path):
    client = Client(should_validate_auth=False)
    mock_download_all_writing_files(
        mocker,
        client,
        {
            'job-1': [('1_a.csv', 'lat,lon\n1,2\n'), ('2_b.csv', 'lat,lon\n3,4\n')],
            'failed-job': [],
            'job-2': [('3_c.csv', 'lat,lon,extra\n5,6,7\n')],
        },
    )

    result = client.download_batch(
        ['job-1', 'failed-job', 'job-2'], directory=str(tmp_path), combine_csv='combined.csv'
    )

    assert result.filename == os.path.join(str(tmp_path), 'combined.csv')
    with open(result.filename) as f:
        assert f.read().splitlines() == ['lat,lon,extra', '1,2,', '3,4,', '5,6,7']
    # Only the combined file is left behind; the individual outputs are discarded.
    assert os.listdir(tmp_path) == ['combined.csv']


def test_download_batch_combine_csv_reports_jobs_without_outputs(mocker, tmp_path, capsys):
    client = Client(should_validate_auth=False)
    mock_download_all_writing_files(
        mocker,
        client,
        {
            'job-1': [('1_a.csv', 'lat,lon\n1,2\n')],
            'failed-job': [],
            'no-granules-job': [],
        },
    )

    result = client.download_batch(
        ['job-1', 'failed-job', 'no-granules-job'],
        directory=str(tmp_path),
        combine_csv='combined.csv',
    )

    assert result.job_ids_without_outputs == ['failed-job', 'no-granules-job']
    stderr = capsys.readouterr().err
    assert '2 of 3 jobs had no output files' in stderr
    assert 'failed-job, no-granules-job' in stderr


def test_download_batch_combine_csv_no_warning_when_every_job_has_outputs(
    mocker, tmp_path, capsys
):
    client = Client(should_validate_auth=False)
    mock_download_all_writing_files(mocker, client, {'job-1': [('1_a.csv', 'lat,lon\n1,2\n')]})

    result = client.download_batch(['job-1'], directory=str(tmp_path), combine_csv='combined.csv')

    assert result.job_ids_without_outputs == []
    assert capsys.readouterr().err == ''


def test_download_batch_combine_csv_include_job_id(mocker, tmp_path):
    client = Client(should_validate_auth=False)
    mock_download_all_writing_files(
        mocker,
        client,
        {
            'job-1': [('1_a.csv', 'lat,lon\n1,2\n'), ('2_b.csv', 'lat,lon\n3,4\n')],
            'failed-job': [],
            'job-2': [('3_c.csv', 'lat,lon\n5,6\n')],
        },
    )

    result = client.download_batch(
        ['job-1', 'failed-job', 'job-2'],
        directory=str(tmp_path),
        combine_csv='combined.csv',
        include_job_id=True,
    )

    with open(result.filename) as f:
        assert f.read().splitlines() == [
            'job_id,lat,lon',
            'job-1,1,2',
            'job-1,3,4',
            'job-2,5,6',
        ]


def test_download_batch_include_job_id_requires_combine_csv(mocker):
    client = Client(should_validate_auth=False)
    download_all_mock = mocker.patch.object(client, 'download_all', return_value=iter([]))

    with pytest.raises(ValueError, match='include_job_id requires combine_csv'):
        client.download_batch(['job-1'], include_job_id=True)

    download_all_mock.assert_not_called()


def test_download_batch_combine_csv_rejects_outputs_with_a_job_id_column(mocker, tmp_path):
    client = Client(should_validate_auth=False)
    mock_download_all_writing_files(
        mocker, client, {'job-1': [('1_a.csv', 'job_id,lat,lon\nabc,1,2\n')]}
    )

    with pytest.raises(ValueError, match='Set include_job_id to False'):
        client.download_batch(
            ['job-1'], directory=str(tmp_path), combine_csv='combined.csv', include_job_id=True
        )

    assert os.listdir(tmp_path) == []


def test_download_batch_combine_csv_keeps_an_existing_job_id_column_by_default(mocker, tmp_path):
    client = Client(should_validate_auth=False)
    mock_download_all_writing_files(
        mocker, client, {'job-1': [('1_a.csv', 'job_id,lat,lon\nabc,1,2\n')]}
    )

    result = client.download_batch(['job-1'], directory=str(tmp_path), combine_csv='combined.csv')

    with open(result.filename) as f:
        assert f.read().splitlines() == ['job_id,lat,lon', 'abc,1,2']


def test_download_batch_combine_csv_keeps_outputs_with_the_same_filename(mocker, tmp_path):
    client = Client(should_validate_auth=False)
    mock_download_all_writing_files(
        mocker,
        client,
        {
            'job-1': [('matchup.csv', 'lat,lon\n1,2\n')],
            'job-2': [('matchup.csv', 'lat,lon\n3,4\n')],
        },
    )

    result = client.download_batch(
        ['job-1', 'job-2'], directory=str(tmp_path), combine_csv='combined.csv'
    )

    with open(result.filename) as f:
        assert f.read().splitlines() == ['lat,lon', '1,2', '3,4']


def test_download_batch_combine_csv_rejects_non_csv_outputs(mocker, tmp_path):
    client = Client(should_validate_auth=False)
    mock_download_all_writing_files(
        mocker,
        client,
        {'job-1': [('1_a.csv', 'lat,lon\n1,2\n'), ('2_b.nc', 'not a csv')]},
    )

    with pytest.raises(ValueError, match='2_b.nc'):
        client.download_batch(['job-1'], directory=str(tmp_path), combine_csv='combined.csv')

    assert os.listdir(tmp_path) == []


def test_download_batch_combine_csv_does_not_overwrite_by_default(mocker, tmp_path):
    client = Client(should_validate_auth=False)
    download_all_mock = mock_download_all_writing_files(
        mocker, client, {'job-1': [('1_a.csv', 'lat,lon\n1,2\n')]}
    )
    existing = tmp_path / 'combined.csv'
    existing.write_text('old\n')

    with pytest.raises(FileExistsError):
        client.download_batch(['job-1'], directory=str(tmp_path), combine_csv='combined.csv')

    assert existing.read_text() == 'old\n'
    download_all_mock.assert_not_called()


def test_download_batch_combine_csv_overwrites_when_requested(mocker, tmp_path):
    client = Client(should_validate_auth=False)
    mock_download_all_writing_files(mocker, client, {'job-1': [('1_a.csv', 'lat,lon\n1,2\n')]})
    existing = tmp_path / 'combined.csv'
    existing.write_text('old\n')

    client.download_batch(
        ['job-1'], directory=str(tmp_path), overwrite=True, combine_csv='combined.csv'
    )

    assert existing.read_text().splitlines() == ['lat,lon', '1,2']


def test_client_environment_not_affected_by_env_var():
    os.environ['ENVIRONMENT'] = 'UAT'
    client = Client(should_validate_auth=False)

    assert client.config.environment == Environment.PROD
    assert client.config.harmony_hostname == 'harmony.earthdata.nasa.gov'

    del os.environ['ENVIRONMENT']


def test_client_custom_environment_not_affected_by_env_var():
    os.environ['ENVIRONMENT'] = 'PROD'
    client = Client(should_validate_auth=False, env=Environment.UAT)

    assert client.config.environment == Environment.UAT
    assert client.config.harmony_hostname == 'harmony.uat.earthdata.nasa.gov'

    del os.environ['ENVIRONMENT']
