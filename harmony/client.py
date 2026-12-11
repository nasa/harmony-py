"""This module defines the main classes used to interact with Harmony.

The classes defined here are also available by importing them from the
top-level ``harmony`` package, e.g.::

    from harmony import Client, Request


Overview of the classes:


    * Collection: A CMR Collection ID

    * BBox: A bounding box (lat/lon) used in Requests

    * Request: A complete Harmony request with all criteria

    * Client: Allows submission of a Harmony Request and getting results

"""

from http.client import ResponseNotReady
import math
import os
import shutil
import sys
from tabnanny import check
import threading
import tempfile
import time
import platform
from uuid import UUID
from requests import Response
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from requests.exceptions import JSONDecodeError
import requests.models
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date, datetime
from shapely.wkt import loads
from typing import (
    Any,
    ContextManager,
    Dict,
    IO,
    Iterator,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Tuple,
    Generator,
    Union,
)
from collections import defaultdict
from urllib import parse

import curlify
import dateutil.parser
import progressbar

from harmony.auth import create_session, validate_auth
from harmony.config import Config, Environment
from harmony.request import (
    Collection,
    BBox,
    WKT,
    Radius,
    LinkType,
    _shapefile_exts_to_mimes,
    BaseRequest,
    OgcBaseRequest,
    CapabilitiesRequest,
    AddLabelsRequest,
    DeleteLabelsRequest,
    JobsRequest,
    StepsRequest,
)
from harmony.util import combine_csv_files, get_json_from_response
from harmony import __version__ as harmony_version

DEFAULT_JOB_LABEL = 'harmony-py'

MAX_INTERMEDIATE_FILE_DOWNLOADS = 50

# Maximum number of job IDs the /jobs/status batch endpoint accepts per request.
MAX_BATCH_STATUS_JOB_IDS = 2000

# Job statuses from which a job will not transition to another status without user
# intervention (e.g. resuming a paused job). Used to know when polling can stop for a job.
TERMINAL_JOB_STATUSES = {'successful', 'failed', 'canceled', 'complete_with_errors', 'paused'}

# Sentinel value that Harmony's steps endpoint produces when a intermediate
# result cannot be turned into a public/valid link. We have to avoid
# attempting to download this value.
PRIVATE_FILE_LOCATION = '<private file location>'

progressbar_widgets = [
    ' [ Processing: ',
    progressbar.Percentage(),
    ' ] ',
    progressbar.Bar(),
    ' [',
    progressbar.RotatingMarker(),
    ']',
]

boolean_params = ['forceAsync', 'concatenate', 'skipPreview', 'ignoreErrors', 'pixelSubset']


def temporal_to_edr_datetime(temporal: dict) -> str:
    datetime_format = '%Y-%m-%dT%H:%M:%SZ'

    if 'start' in temporal and temporal['start'] is not None:
        start_str = temporal['start'].strftime(datetime_format)
    else:
        start_str = '..'

    if 'stop' in temporal and temporal['stop'] is not None:
        stop_str = temporal['stop'].strftime(datetime_format)
    else:
        stop_str = '..'

    return f'{start_str}/{stop_str}'


class BatchStatus(NamedTuple):
    """Status breakdown for a batch of jobs, as returned by ``wait_for_batch()``.

    ``counts`` and ``job_ids`` are both keyed by job status (e.g. ``'successful'``,
    ``'failed'``). Every status in ``TERMINAL_JOB_STATUSES`` is present even if no job in
    the batch ended up in that status, and both are defaultdicts, so looking up any other
    status (including one Harmony introduces in the future) returns ``0`` / ``[]`` rather
    than raising a ``KeyError``.
    """

    counts: Dict[str, int]
    job_ids: Dict[str, List[str]]


class CombinedCsvResult(NamedTuple):
    """The result of ``download_batch()`` with ``combine_csv``.

    ``filename`` is the path of the combined CSV file. ``job_ids_without_outputs`` lists, in
    batch order, the jobs that contributed no rows because they had no output files (e.g. a
    job that failed or found no matching granules).
    """

    filename: str
    job_ids_without_outputs: List[str]


class ProcessingFailedException(Exception):
    """Indicates a Harmony job has failed during processing"""

    def __init__(self, job_id: str, message: str):
        """Constructs the exception
        Args:
            job_id: The ID of the job that failed
            message: The reason given for the failure
        """
        super().__init__(message)
        self.job_id = job_id


class BatchSubmissionException(Exception):
    """Indicates that one or more requests in a ``submit_batch()`` batch failed to submit.

    The other requests in the batch were still submitted, so their results (typically Harmony
    Job IDs) are kept here rather than lost: ``results`` has one per request, with None for
    each request that failed, and ``job_ids`` has only those of the requests that were
    submitted, in batch order, ready to pass to ``wait_for_batch()`` and ``download_batch()``.
    """

    def __init__(self, results: List[Any], errors: Dict[int, Exception]):
        """Constructs the exception
        Args:
            results: One result per request in the batch, in the same order as the
                requests: what ``submit()`` returned, or None for a request that failed.
            errors: The exception raised for each request that failed, keyed by that
                request's index in the batch.
        """
        failures = '; '.join(f'request {index}: {error}' for index, error in errors.items())
        super().__init__(
            f'{len(errors)} of {len(results)} requests in the batch failed to submit: {failures}'
        )
        self.results = results
        self.errors = errors
        self.job_ids = [result for index, result in enumerate(results) if index not in errors]


# Mapping of request types to their corresponding URL endpoints
# Uses lambda functions to dynamically construct URLs based on the request type
# and request.
request_url_map = {
    CapabilitiesRequest: lambda self, request: f'{self.config.root_url}/capabilities',
    AddLabelsRequest: lambda self, request: f'{self.config.root_url}/labels',
    DeleteLabelsRequest: lambda self, request: f'{self.config.root_url}/labels',
    JobsRequest: lambda self, request: f'{self.config.root_url}/jobs',
    StepsRequest: lambda self, request: f'{self.config.root_url}/jobs/{request.job_id}/steps',
}


class Client:
    """A Harmony client object which can be used to submit requests to Harmony.

    Examples:

    With no arguments::

        >>> client = Client()

    will create a Harmony client that will either use the EDL_USERNAME & EDL_PASSWORD
    environment variables to authenticate with Earthdata Login, or will use the credentials
    in the user's ``.netrc`` file, if one is available.

    To explicitly include the user's credentials::

        >>> client = Client(auth=('rfeynman', 'quantumf1eld5'))

    You can also create a Harmony client using user's EDL token::

        >>> client = Client(token='myEDLTokenValue')

    By default, the Client will validate the provided credentials immediately. This can be
    disabled by passing ``should_validate_auth=False``.
    """

    zarr_download_exception_msg = (
        'The zarr library must be used for zarr files. '
        'See https://github.com/nasa/harmony/blob/main/docs/Harmony%20Feature%20Examples.ipynb '
        'for zarr library usage example.'
    )
    zarr_download_exception = Exception(zarr_download_exception_msg)

    def __init__(
        self,
        *,
        auth: Optional[Tuple[str, str]] = None,
        should_validate_auth: bool = True,
        env: Environment = Environment.PROD,
        token: str | None = None,
        # How often to poll Harmony for updated information during job processing
        check_interval: float = 3.0,  # in seconds
        download_timeout: float
        | tuple[float | None, float | None]
        | list[float | None]
        | None = None,
    ):
        """Creates a Harmony Client that can be used to interact with Harmony.

        Args:
            auth : A tuple of the format ('edl_username', 'edl_password')
            should_validate_auth: Whether EDL credentials will be validated.
            download_timeout: Optional socket timeout for file downloads, in seconds.
                A positive finite number applies to both connection and read timeouts; a
                two-item tuple/list supplies separate (connect, read) values, each a positive
                finite number or None. None preserves unlimited waits. Read timeouts limit
                inactivity, not total download duration, and retries may extend the total
                elapsed time. Job polling and authentication are unaffected.
        """
        timeout_error = (
            'download_timeout must be None, a positive finite number, or a two-item '
            'tuple/list containing positive finite numbers or None.'
        )

        def validate_timeout_value(value):
            if value is None:
                return
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value <= 0
            ):
                raise ValueError(timeout_error)

        if isinstance(download_timeout, (tuple, list)):
            if len(download_timeout) != 2:
                raise ValueError(timeout_error)
            for value in download_timeout:
                validate_timeout_value(value)
            download_timeout = tuple(download_timeout)
        else:
            validate_timeout_value(download_timeout)

        self.config = Config(env)
        self.session = None
        self.auth = auth
        self.token = token
        self.check_interval = check_interval
        self.download_timeout = download_timeout

        num_workers = int(self.config.NUM_REQUESTS_WORKERS)
        self.executor = ThreadPoolExecutor(max_workers=num_workers)

        # Tracks which download hosts have already completed EDL authentication to
        # prevent multiple requests from simultaneously attempting and hitting errors.
        # See _host_lock().
        self._authenticated_hosts = set()
        self._host_locks_guard = threading.Lock()
        self._host_locks: Dict[str, threading.Lock] = {}

        if should_validate_auth:
            validate_auth(self.config, self._session())

    def _session(self):
        """Creates (if needed) and returns the Client's requests Session."""
        if self.session is None:
            if self.token:
                self.session = create_session(self.config, token=self.token)
            else:
                self.session = create_session(self.config, auth=self.auth)
            retry_strategy = Retry(
                total=5,
                backoff_factor=1,  # Exponential: 1, 2, 4, 8, 16s, before jitter/capping below
                backoff_jitter=1,  # Adds a random 0-1s to each wait to avoid thundering herd
                backoff_max=5,  # No single retry waits longer than 5 seconds
                status_forcelist=[429, *range(500, 600)],
                allowed_methods=['GET', 'POST'],
                raise_on_status=False,
            )
            adapter = HTTPAdapter(max_retries=retry_strategy)
            self.session.mount('https://', adapter)
            self.session.mount('http://', adapter)

        return self.session

    def _http_method(self, request: BaseRequest) -> str:
        """Returns the HTTP method to use for the given request."""
        return request.http_method.value

    def _edr_route(self, spatial: WKT) -> str:
        """Returns the EDR route for the given WKT spatial constraint."""
        if isinstance(spatial, Radius):
            return 'radius'
        return self._wkt_to_edr_route(spatial.wkt)

    def _wkt_to_edr_route(self, wkt_string: str) -> str:
        """Returns the EDR route for the given WKT string."""
        # Load the WKT string into a Shapely geometry object
        geometry = loads(wkt_string)

        if geometry.geom_type == 'Polygon' or geometry.geom_type == 'MultiPolygon':
            return 'area'
        elif geometry.geom_type == 'Point' or geometry.geom_type == 'MultiPoint':
            return 'position'
        elif geometry.geom_type == 'LineString' or geometry.geom_type == 'MultiLineString':
            return 'trajectory'
        else:
            raise Exception(f'Unsupported geometry type: {geometry.geom_type}')

    def _submit_url(self, request: BaseRequest) -> str:
        """Constructs the URL for the request that is used to submit a new Harmony Job."""
        if isinstance(request, OgcBaseRequest):
            if request.is_edr_request():
                return (
                    f'{self.config.root_url}'
                    f'/ogc-api-edr/1.1.0/collections'
                    f'/{request.collection.id}'
                    f'/{self._edr_route(request.spatial)}'
                )
            else:
                return (
                    f'{self.config.root_url}'
                    f'/{request.collection.id}'
                    f'/ogc-api-coverages/1.0.0/collections/parameter_vars/coverage/rangeset'
                )
        else:
            return request_url_map[type(request)](self, request)

    def _status_url(
        self,
        job_id: str,
        link_type: LinkType = LinkType.https,
        page: int = None,
        limit: int = None,
    ) -> str:
        """Constructs the URL for the Job that is used to get its status.

        Args:
            job_id: UUID string for the job to be fetched
            link_type: The type of link to output, s3:// or https://
            page: The 1-indexed page of the job's output links to fetch, matching Harmony's
                own ``page`` query parameter.
            limit: The number of output links per page, matching Harmony's own ``limit``
                query parameter.
        """
        url = f'{self.config.root_url}/jobs/{job_id}?linktype={link_type.value}'
        if page is not None:
            url += f'&page={page}'
        if limit is not None:
            url += f'&limit={limit}'
        return url

    def _job_status_batch_url(self) -> str:
        """Constructs the URL for the lightweight batch job status endpoint."""
        return f'{self.config.root_url}/jobs/status'

    def _pause_url(self, job_id: str, link_type: LinkType = LinkType.https) -> str:
        """Constructs the URL for the Job that is used to pause it."""
        return f'{self.config.root_url}/jobs/{job_id}/pause?linktype={link_type.value}'

    def _resume_url(self, job_id: str, link_type: LinkType = LinkType.https) -> str:
        """Constructs the URL for the Job that is used to resume it."""
        return f'{self.config.root_url}/jobs/{job_id}/resume?linktype={link_type.value}'

    def _cancel_url(self, job_id: str) -> str:
        """Constructs the URL for the Job that is used to pause it."""
        return f'{self.config.root_url}/jobs/{job_id}/cancel'

    def _cloud_access_url(self) -> str:
        return f'{self.config.root_url}/cloud-access'

    def _params(self, request: BaseRequest) -> dict:
        """Creates a dictionary of request query parameters from the given request."""
        params = {}
        skipped_params = ['shapefile']
        if isinstance(request, OgcBaseRequest):
            if request.is_edr_request():
                # use string in lowercase as value to match how boolean values
                # in params are converted below
                params['forceAsync'] = 'true'
                if request.spatial:
                    params['coords'] = request.spatial.wkt
                if isinstance(request.spatial, Radius):
                    params['within'] = request.spatial.within
                    params['within-units'] = request.spatial.within_units
                if request.temporal:
                    params['datetime'] = temporal_to_edr_datetime(request.temporal)

                subset = self._dimension_subset_params(request)
                if len(subset) > 0:
                    params['subset'] = subset
            else:
                params['forceAsync'] = 'true'
                subset = (
                    self._spatial_subset_params(request)
                    + self._temporal_subset_params(request)
                    + self._dimension_subset_params(request)
                )

                if len(subset) > 0:
                    params['subset'] = subset
            if os.getenv('EXCLUDE_DEFAULT_LABEL') != 'true':
                labels = request.labels or []
                labels.append(DEFAULT_JOB_LABEL)
                params['label'] = labels
                skipped_params.append('label')

        query_params = [pv for pv in request.parameter_values() if pv[0] not in skipped_params]
        for p, val in query_params:
            if isinstance(val, str):
                params[p] = val
            elif isinstance(val, bool):
                params[p] = str(val).lower()
            elif isinstance(val, list) and not isinstance(val[0], str):
                params[p] = ','.join([str(v) for v in val])
            else:
                params[p] = val

        return params

    def _headers(self) -> dict:
        """
        Create (if needed) and return a dictionary of headers.
        Code partially adapted from:
            https://github.com/requests/toolbelt/blob/master/requests_toolbelt/utils/user_agent.py
        """
        if 'headers' not in self.__dict__:
            session = self._session()
            existing_user_agent_header = session.headers.get('User-Agent')
            if existing_user_agent_header:
                user_agent_content = set([existing_user_agent_header])
            else:
                user_agent_content = set([])

            # Get harmony package info
            user_agent_content.add(f'harmony-py/{harmony_version}')

            # Get platform info
            try:
                p_system = platform.system()
                p_release = platform.release()
                user_agent_content.add(f'{p_system}/{p_release}')
            except Exception as e:
                print(
                    'Following exception was caught '
                    'when building user-agent headers for harmony-py:'
                )
                print(e)

            # Get implementation info
            try:
                implementation = platform.python_implementation()
                implementation_version = platform.python_version()
                user_agent_content.add(f'{implementation}/{implementation_version}')
            except Exception as e:
                print(
                    'Following exception was caught '
                    'when building user-agent headers for harmony-py:'
                )
                print(e)

            # Build headers
            if user_agent_content:
                self.headers = {'User-Agent': ' '.join(user_agent_content)}
            else:
                self.headers = {}

        return self.headers

    def _spatial_subset_params(self, request: OgcBaseRequest) -> list:
        """Creates a dictionary of spatial subset query parameters."""
        if request.spatial:
            lon_left, lat_lower, lon_right, lat_upper = request.spatial
            return [f'lat({lat_lower}:{lat_upper})', f'lon({lon_left}:{lon_right})']
        else:
            return []

    def _temporal_subset_params(self, request: OgcBaseRequest) -> list:
        """Creates a dictionary of temporal subset query parameters."""
        if request.temporal:
            t = request.temporal
            start = t['start'].isoformat() if 'start' in t else None
            stop = t['stop'].isoformat() if 'stop' in t else None
            start_quoted = f'"{start}"' if start else '*'
            stop_quoted = f'"{stop}"' if stop else '*'
            return [f'time({start_quoted}:{stop_quoted})']
        else:
            return []

    def _dimension_subset_params(self, request: OgcBaseRequest) -> list:
        """Creates a list of dimension subset query parameters."""
        if request.dimensions and len(request.dimensions) > 0:
            dimensions = []
            for dim in request.dimensions:
                dim_min = dim.min if dim.min is not None else '*'
                dim_max = dim.max if dim.max is not None else '*'
                dim_query_param = f'{dim.name}({dim_min}:{dim_max})'
                dimensions.append(dim_query_param)
            return dimensions
        else:
            return []

    @contextmanager
    def _files(self, request) -> ContextManager[Mapping[str, Any]]:
        """Creates a dictionary of multipart file POST parameters from the given request."""
        file_param_names = ['shapefile']
        file_params = dict([pv for pv in request.parameter_values() if pv[0] in file_param_names])

        result = {}
        files = []
        try:
            shapefile_param = file_params.get('shapefile', None)
            if shapefile_param:
                shapefile_ext = shapefile_param.split('.').pop().lower()
                mime = _shapefile_exts_to_mimes[shapefile_ext]
                shapefile = open(shapefile_param, 'rb')
                files.append(shapefile)
                result['shapefile'] = ('shapefile', shapefile, mime)

            yield result
        finally:
            for f in files:
                f.close()

    def _params_dict_to_files(self, params: Mapping[str, Any]) -> List[Tuple[None, str, None]]:
        """Returns the given parameter mapping as a list of tuples suitable for multipart POST
        Args:
            params: A dictionary of parameter mappings as returned by self._params(request)

        Returns:
            A list of tuples suitable for passing to a requests multipart upload corresponding
            to the provided parameters
        """
        result = []
        for key, values in params.items():
            if key in ('granuleId', 'variable') and isinstance(values, list):
                # Include all granuleId and variable values in a single file boundary as a
                # comma separated list to avoid creating too many file boundaries. Harmony
                # limits the number of multipart form parts per request.
                concatenated_values = ','.join(map(str, values))
                result.append((key, (None, concatenated_values, None)))
            else:
                if not isinstance(values, list):
                    values = [values]
                result += [(key, (None, str(value), None)) for value in values]
        return result

    def _get_prepared_request(
        self, request: BaseRequest, for_browser=False
    ) -> requests.models.PreparedRequest:
        """Returns a :requests.models.PreparedRequest: object for the given harmony Request

        Args:
            request: The Harmony Request to prepare
            for_browser: if True only the url with query params will be returned

        Returns:
            A PreparedRequest

        """
        session = self._session()
        params = self._params(request)
        headers = self._headers()

        method = self._http_method(request)
        with self._files(request) as files:
            if (files or method == 'POST') and not for_browser:
                # Ideally this should just be files=files, params=params but Harmony
                # cannot accept both files and query params now.  (HARMONY-290)
                # Inflate params to a list of tuples that can be passed as multipart
                # form-data.  This must be done this way due to e.g. "subset" having
                # multiple values

                # Note: harmony only supports multipart/form-data which is why we use
                # the workaround with files rather than `data=params` even when there
                # is no shapefile to send

                if request.is_edr_request():
                    r = requests.models.Request(
                        'POST', self._submit_url(request), json=params, headers=headers
                    )
                else:
                    param_items = self._params_dict_to_files(params)
                    file_items = [(k, v) for k, v in files.items()]
                    all_files = param_items + file_items

                    r = requests.models.Request(
                        'POST', self._submit_url(request), files=all_files, headers=headers
                    )
            else:
                if files:
                    raise Exception('Cannot include shapefile as URL query parameter')

                r = requests.models.Request(
                    method, self._submit_url(request), params=params, headers=headers
                )

            prepped_request = session.prepare_request(r)
            if for_browser:
                prepped_request.headers = None

        return prepped_request

    def _handle_error_response(self, response: Response):
        """Raises the appropriate exception based on the response
        received from Harmony. Tries to pull out an error message
        from a Harmony JSON response when possible.

        Args:
            response: The Response from Harmony

        Raises:
            Exception with a Harmony error message or a more generic
            HTTPError
        """
        if 'application/json' in response.headers.get('Content-Type', ''):
            exception_message = None
            try:
                response_json = response.json()
                if hasattr(response_json, 'get'):
                    exception_message = response_json.get('description')
                    if not exception_message:
                        exception_message = response_json.get('error')
            except JSONDecodeError:
                pass
            if exception_message:
                raise Exception(response.reason, exception_message)
        response.raise_for_status()

    def request_as_curl(self, request: BaseRequest) -> str:
        """Returns a curl command representation of the given request.
        **Note** Authorization headers will be masked to reduce risk of
        accidental exposure. Also, cookies containing the string 'token'
        will be removed from the curl command.

        Args:
            request: The Request to build a curl command for

        Returns:
            An equivalent curl command as based on this client and request.
        """
        prepped_request = self._get_prepared_request(request)
        if 'Authorization' in prepped_request.headers:
            prepped_request.headers['Authorization'] = '*****'
        if 'Cookie' in prepped_request.headers and 'token' in prepped_request.headers['Cookie']:
            cooks = self._session().cookies.get_dict()
            del prepped_request.headers['Cookie']
            cooks['token'] = '*****'
            prepped_request.prepare_cookies(cooks)
        return curlify.to_curl(prepped_request)

    def request_as_url(self, request: BaseRequest) -> str:
        """Returns a URL string representation of the given request.
        **Note** Headers and cookies are not included, just the URL.
        Shapefiles are not supported.

        Args:
            request: The Request to build the URL string for

        Returns:
            A URL string that can be pasted into a browser.
        :raises
            Exception: if a shapefile is included in the request.
        """
        return self._get_prepared_request(request, for_browser=True).url

    def submit(self, request: BaseRequest) -> any:
        """Submits a request to Harmony and returns the Harmony Job ID.

        Args:
            request: The Request to submit to Harmony (will be validated before sending)

        Returns:
            The Harmony Job ID for request done through async jobs
            The JSON response for direct download request
            The capabilities response for capabilities request
        """
        if not request.is_valid():
            msgs = ', '.join(request.error_messages())
            raise Exception(f'Cannot submit the request due to the following errors: [{msgs}]')

        session = self._session()

        response = session.send(self._get_prepared_request(request))

        if response.ok:
            if isinstance(request, OgcBaseRequest):
                body = get_json_from_response(response)
                if body['status'] == 'successful':
                    return body
                else:
                    return body['jobID']
            else:
                try:
                    return response.json()
                except requests.exceptions.JSONDecodeError:
                    print(f'Request is successful. Raw response: {response.text}')
        else:
            self._handle_error_response(response)

    def submit_batch(self, requests: List[BaseRequest]) -> List[any]:
        """Submits a batch of requests to Harmony concurrently.

        This is a convenience wrapper around calling ``submit()`` once per request, useful
        when you have many requests to send and don't want to wait for each one to be
        accepted before submitting the next.

        Args:
            requests: The Requests to submit to Harmony (each will be validated before
                sending, same as ``submit()``).

        Returns:
            A list of results, in the same order as ``requests``, one per request as
            returned by ``submit()`` (typically a Harmony Job ID).

        Raises:
            BatchSubmissionException: If any request fails to submit, e.g. because Harmony
                rejects it with "No matching granules found". It's raised only after every
                request in the batch has been submitted, and holds the results of the
                requests that were submitted (``results``, with None for each request that
                failed, and ``job_ids``, with only the submitted requests' results) and the
                exception for each request that failed (``errors``, keyed by the request's
                index in ``requests``).
        """
        futures = [self.executor.submit(self.submit, request) for request in requests]
        results = []
        errors = {}
        for index, future in enumerate(futures):
            try:
                results.append(future.result())
            except Exception as e:
                results.append(None)
                errors[index] = e
        if errors:
            raise BatchSubmissionException(results, errors) from next(iter(errors.values()))
        return results

    def status(self, job_id: str) -> dict:
        """Retrieve a submitted job's metadata from Harmony.

        Args:
            job_id: UUID string for the job you wish to interrogate.

        Returns:
            A dict of metadata.

        Raises:
            Exception: This can happen if an invalid job_id is provided or Harmony services
              can't be reached.
        """
        session = self._session()
        response = session.get(self._status_url(job_id))
        if response.ok:
            fields = [
                'status',
                'message',
                'progress',
                'createdAt',
                'updatedAt',
                'dataExpiration',
                'request',
                'errors',
                'numInputGranules',
            ]
            status_subset = {k: v for k, v in response.json().items() if k in fields}
            created_at_dt = dateutil.parser.parse(status_subset['createdAt'])
            updated_at_dt = dateutil.parser.parse(status_subset['updatedAt'])

            status_json = {
                'status': status_subset['status'],
                'message': status_subset['message'].replace(
                    ' The job may be resumed using the provided link.', ''
                ),
                'progress': status_subset['progress'],
                'created_at': created_at_dt,
                'updated_at': updated_at_dt,
                'created_at_local': created_at_dt.replace(microsecond=0).astimezone().isoformat(),
                'updated_at_local': updated_at_dt.replace(microsecond=0).astimezone().isoformat(),
                'request': status_subset['request'],
                'num_input_granules': int(status_subset['numInputGranules']),
            }
            if 'dataExpiration' in status_subset:
                data_expiration_dt = dateutil.parser.parse(status_subset['dataExpiration'])
                data_expiration_local = (
                    data_expiration_dt.replace(microsecond=0).astimezone().isoformat()
                )
                status_json['data_expiration'] = data_expiration_dt
                status_json['data_expiration_local'] = data_expiration_local
            if 'errors' in status_subset:
                status_json['errors'] = status_subset['errors']
            return status_json
        else:
            self._handle_error_response(response)

    def pause(self, job_id: str):
        """Pause a job.

        Args:
            job_id: UUID string for the job you wish to pause.
        Raises:
            Exception: This can happen if an invalid job_id is provided or Harmony services
              can't be reached or the job cannot be paused (usually because it is already
              in a terminal state).
        """
        session = self._session()
        response = session.get(self._pause_url(job_id))
        if not response.ok:
            if response.status_code == 409:
                # 409 means we could not pause - the json will have a reason
                message = response.json().get('description')
                raise Exception(response.reason, message)
            else:
                response.raise_for_status()

    def resume(self, job_id: str):
        """Resume a job.

        Args:
            job_id: UUID string for the job you wish to resume.
        Raises:
            Exception: This can happen if an invalid job_id is provided or Harmony services
              can't be reached or the job cannot be resumed (usually because it is already
              in a terminal state).
        """
        session = self._session()
        response = session.get(self._resume_url(job_id))
        if response.status_code == 409:
            # 409 means we could not resume - the json will have a reason
            message = response.json().get('description')
            raise Exception(response.reason, message)
        else:
            response.raise_for_status()

    def cancel(self, job_id: str):
        """Cancel a job.

        Args:
            job_id: UUID string for the job you wish to cancel.
        Raises:
            Exception: This can happen if an invalid job_id is provided or Harmony services
              can't be reached or the job cannot be canceled (usually because it is already
              in a terminal state).
        """
        session = self._session()
        response = session.get(self._cancel_url(job_id))
        if not response.ok:
            if response.status_code == 409:
                # 409 means we could not cancel - the json will have a reason
                message = response.json().get('description')
                raise Exception(response.reason, message)
            else:
                response.raise_for_status()

    def progress(self, job_id: str) -> Tuple[int, str, str]:
        """Retrieve a submitted job's completion status in percent.

        Args:
            job_id: UUID string for the job you wish to interrogate.

        Returns:
            A tuple of: The job's processing progress as a percentage, the job's processing state,
            and the job's status message

        Raises:
            Exception: This can happen if an invalid job_id is provided or Harmony services
              can't be reached.
        """
        session = self._session()
        response = session.get(self._status_url(job_id))
        if response.ok:
            json = response.json()
            return int(json['progress']), json['status'], json['message']
        else:
            self._handle_error_response(response)

    def _poll_job_statuses(self, job_ids: List[str]) -> dict:
        """Fetches status and progress for a batch of jobs using the lightweight batch
        status endpoint, making as few HTTP calls as possible.

        Args:
            job_ids: The Harmony Job IDs to look up. Chunked into requests of at most
                ``MAX_BATCH_STATUS_JOB_IDS`` job IDs each.

        Returns:
            A dict mapping each job ID to a dict with ``status`` and ``progress`` keys.

        Raises:
            Exception: If any of the job IDs could not be found, or a request fails.
        """
        session = self._session()
        statuses = {}
        for i in range(0, len(job_ids), MAX_BATCH_STATUS_JOB_IDS):
            chunk = job_ids[i : i + MAX_BATCH_STATUS_JOB_IDS]
            response = session.post(self._job_status_batch_url(), json={'jobIDs': chunk})
            if response.ok:
                body = response.json()
                not_found = body.get('notFoundJobIDs') or []
                if not_found:
                    raise Exception(f'Could not find job(s): {", ".join(not_found)}')
                for job_status in body['jobStatuses']:
                    statuses[job_status['jobID']] = job_status
            else:
                self._handle_error_response(response)
        return statuses

    def _poll_progress(self, job_id: str) -> Tuple[int, str]:
        """Fetches a single job's progress and status via the lightweight batch status
        endpoint.

        Args:
            job_id: UUID string for the job to poll.

        Returns:
            A tuple of the job's processing progress as a percentage and its processing
            state.
        """
        job_status = self._poll_job_statuses([job_id])[job_id]
        return int(job_status['progress']), job_status['status']

    def _poll_status_and_message(self, job_id: str) -> Tuple[int, str, Optional[str]]:
        """Polls a job's progress and status via the lightweight batch status endpoint.

        Once the job reaches a terminal status, makes one additional call to
        ``progress()`` (the full ``/jobs/{id}`` endpoint) to fetch the authoritative status
        message, exactly as callers would have gotten before this endpoint existed.

        Args:
            job_id: UUID string for the job to poll.

        Returns:
            A tuple of the job's processing progress as a percentage, its processing state,
            and its status message (``None`` if the job has not yet reached a terminal
            status).
        """
        progress, status = self._poll_progress(job_id)
        if status in TERMINAL_JOB_STATUSES:
            progress, status, message = self.progress(job_id)
        else:
            message = None
        return progress, status, message

    def wait_for_processing(self, job_id: str, show_progress: bool = False) -> None:
        """Retrieve a submitted job's completion status in percent.

        Args:
            job_id: UUID string for the job you wish to interrogate.

        Returns:
            The job's processing progress as a percentage.

        :raises
            Exception: This can happen if an invalid job_id is provided or Harmony services
            can't be reached.
        """
        # How often to refresh the screen for progress updates and animating spinners.
        ui_update_interval = 0.33  # in seconds
        running_w_errors_logged = False

        intervals = round(self.check_interval / ui_update_interval)
        if show_progress:
            with progressbar.ProgressBar(max_value=100, widgets=progressbar_widgets) as bar:
                progress = 0
                while progress < 100:
                    progress, status, message = self._poll_status_and_message(job_id)
                    if status == 'failed':
                        raise ProcessingFailedException(job_id, message)
                    if status == 'canceled':
                        print('Job has been canceled.')
                        break
                    if status == 'paused':
                        print('\nJob has been paused. Call `resume()` to resume.', file=sys.stderr)
                        break
                    if not running_w_errors_logged and status == 'running_with_errors':
                        print('\nJob is running with errors.', file=sys.stderr)
                        running_w_errors_logged = True

                    # This gets around an issue with progressbar. If we update() with 0, the
                    # output shows up as "N/A". If we update with, e.g. 0.1, it rounds down or
                    # truncates to 0 but, importantly, actually displays that.
                    if progress == 0:
                        progress = 0.1

                    for _ in range(intervals):
                        bar.update(progress)  # causes spinner to rotate even when no data change
                        sys.stdout.flush()  # ensures correct behavior in Jupyter notebooks
                        if progress >= 100:
                            break
                        else:
                            time.sleep(ui_update_interval)
        else:
            progress = 0
            while progress < 100:
                progress, status, message = self._poll_status_and_message(job_id)
                if status == 'failed':
                    raise ProcessingFailedException(job_id, message)
                if status == 'canceled':
                    break
                if status == 'paused':
                    print('Job has been paused. Call `resume()` to resume.', file=sys.stderr)
                    break
                if not running_w_errors_logged and status == 'running_with_errors':
                    print('\nJob is running with errors.', file=sys.stderr)
                    running_w_errors_logged = True
                time.sleep(self.check_interval)

    def wait_for_batch(self, job_ids: List[str], show_progress: bool = False) -> BatchStatus:
        """Waits for a batch of jobs to each reach a terminal state, polling all of them in
        as few HTTP calls as possible rather than polling one job at a time.

        Args:
            job_ids: The Harmony Job IDs to wait for.
            show_progress: Whether a progress bar should show via stdout, tracking how many
                of the jobs have reached a terminal state.

        Returns:
            A BatchStatus with ``counts`` (number of jobs per final status) and ``job_ids``
            (the list of job IDs per final status).
        """
        pending_job_ids = list(job_ids)
        final_status_by_job_id = {}

        def poll_round():
            nonlocal pending_job_ids
            statuses = self._poll_job_statuses(pending_job_ids)
            still_pending = []
            for job_id, job_status in statuses.items():
                if job_status['status'] in TERMINAL_JOB_STATUSES:
                    final_status_by_job_id[job_id] = job_status['status']
                else:
                    still_pending.append(job_id)
            pending_job_ids = still_pending

        if show_progress:
            with progressbar.ProgressBar(
                max_value=len(job_ids), widgets=progressbar_widgets
            ) as bar:
                while pending_job_ids:
                    poll_round()
                    bar.update(len(job_ids) - len(pending_job_ids))
                    if pending_job_ids:
                        time.sleep(self.check_interval)
        else:
            while pending_job_ids:
                poll_round()
                if pending_job_ids:
                    time.sleep(self.check_interval)

        job_ids_by_status = defaultdict(list)
        for status in TERMINAL_JOB_STATUSES:
            job_ids_by_status[status]  # seed known statuses so they're always present
        for job_id in job_ids:
            job_ids_by_status[final_status_by_job_id[job_id]].append(job_id)

        counts = defaultdict(int, {status: len(ids) for status, ids in job_ids_by_status.items()})

        return BatchStatus(counts=counts, job_ids=job_ids_by_status)

    def result_json(
        self, job_id: str, show_progress: bool = False, link_type: LinkType = LinkType.https
    ) -> str:
        """Retrieve a job's final json output.

        Harmony jobs' output is built as the job is processed and this method fetches the complete
        and final output.

        Args:
            job_id: UUID string for the job you wish to interrogate.
            show_progress: Whether a progress bar should show via stdout.
            link_type: The type of link to output, s3:// or https://

        Returns:
            The job's complete json output.
        """
        try:
            self.wait_for_processing(job_id, show_progress)
        except ProcessingFailedException:
            pass
        return self._get_json(self._status_url(job_id, link_type))

    def _get_json(self, url: str) -> str:
        """Gets and parses the JSON at the given URL

        Args:
            url: The URL to get

        Returns:
            The parsed JSON contents of the given URL
        """
        response = self._session().get(url)
        response.raise_for_status()
        return response.json()

    def _result_pages(
        self,
        job_id: str,
        show_progress: bool = False,
        link_type: LinkType = LinkType.https,
        allow_incomplete: bool = False,
        page: int = None,
        limit: int = None,
    ) -> Generator[object, None, None]:
        """Yields each page of results for the provided job ID

        Args:
            job_id: UUID string for the job to be fetched
            show_progress: Whether a progress bar should show via stdout.
            link_type: The type of link to output, s3:// or https://
            allow_incomplete: If True, does not wait for the job to reach a terminal state,
                and instead returns whatever result pages are currently available.
            page: The 1-indexed page of output links to fetch, matching Harmony's own
                ``page`` query parameter. If provided, only this single page is yielded
                rather than following every ``next`` link.
            limit: The number of output links per page, matching Harmony's own ``limit``
                query parameter.

        Returns:
            A generator for each page of results, loaded on demand
        """
        if not allow_incomplete:
            self.wait_for_processing(job_id, show_progress)
        next_url = self._status_url(job_id, link_type, page=page, limit=limit)
        while next_url:
            response = self._get_json(next_url)
            yield response
            if page is not None or limit is not None:
                return
            links = response.get('links', [])
            next_url = next((x['href'] for x in links if x['rel'] == 'next'), None)

    def result_urls(
        self,
        job_id: str,
        show_progress: bool = False,
        link_type: LinkType = LinkType.https,
        page: int = None,
        limit: int = None,
        allow_incomplete: bool = False,
    ) -> Generator[str, None, None]:
        """Retrieve the data URLs for a job.

        The URLs include links to all of the jobs data output. Blocks until the Harmony job is
        done processing, unless ``allow_incomplete`` is True.

        Args:
            job_id: UUID string for the job you wish to interrogate.
            show_progress: Whether a progress bar should show via stdout.
            link_type: The type of link to output, s3:// or https://
            page: The 1-indexed page of output links to fetch, matching Harmony's own
                ``page`` query parameter. Must be an integer greater than 0. Defaults to
                returning every page (i.e. all URLs), unless ``limit`` is provided, in which
                case it defaults to page 1. If ``page``/``limit`` go beyond the available
                results, an empty list is returned rather than an error.
            limit: The number of output links per page, matching Harmony's own ``limit``
                query parameter. Must be an integer between 1 and 2000, inclusive.
            allow_incomplete: If True, returns the URLs available so far without waiting for the
                job to reach a terminal state. Defaults to False, which only returns URLs once
                the job has reached a terminal state.

        Returns:
            The job's (optionally paged) list of data URLs.

        Raises:
            ValueError: If ``page`` is not an integer greater than 0, or ``limit`` is not an
                integer between 1 and 2000 inclusive.
        """
        if page is not None and (not isinstance(page, int) or isinstance(page, bool) or page < 1):
            raise ValueError('page must be an integer greater than 0.')
        if limit is not None and (
            not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 2000
        ):
            raise ValueError('limit must be an integer between 1 and 2000, inclusive.')
        if page is None and limit is not None:
            page = 1

        for result_page in self._result_pages(
            job_id, show_progress, link_type, allow_incomplete, page=page, limit=limit
        ):
            for link in result_page.get('links', []):
                if link['rel'] == 'data':
                    yield link['href']

    def _is_staged_result(self, url: str) -> str:
        """Check if the URL indicates that the data is associated with actual
        service outputs (as opposed to a download link for example).

        Args:
            url: The location (URL) of the file to be downloaded

        Returns:
            A boolean indicating whether the data is staged data.
        """
        if 'harmony' not in url:
            return False
        url_parts = url.split('/')
        possible_uuid = url_parts[-3]
        possible_item_id = url_parts[-2]
        try:
            uuid_obj = UUID(possible_uuid, version=4)
        except ValueError:
            return False
        if str(uuid_obj) != possible_uuid:
            return False
        if not possible_item_id.isnumeric():
            return False
        return True

    def get_download_filename_from_url(self, url: str) -> str:
        """For a given URL, returns the filename that will be used for download.
        It will include a Harmony generated ID prefix if the data is staged.

        Args:
            url: The location (URL) of the file to be downloaded

        Returns:
            The filename that will be used to name the downloaded file.
        """
        name_result = None
        url_no_query = parse.urlunparse(parse.urlparse(url)._replace(query=''))
        url_parts = url_no_query.split('/')
        original_filename = url_parts[-1]

        is_staged_result = self._is_staged_result(url_no_query)
        if not is_staged_result:
            name_result = original_filename
        else:
            item_id = url_parts[-2]
            name_result = f'{item_id}_{original_filename}'
        return name_result.replace(':', '_')

    def _host_lock(self, host: str) -> threading.Lock:
        """Returns a lock specific to the given host, creating it on first use."""
        with self._host_locks_guard:
            if host not in self._host_locks:
                self._host_locks[host] = threading.Lock()
            return self._host_locks[host]

    def _fetch_and_save_file(
        self, session, url: str, filename: str, chunksize: int, verbose: bool
    ) -> None:
        """Issues the actual HTTP request for ``_download_file`` and writes the response
        body to a temporary file before replacing ``filename`` on success. Split out
        so the very first request to a given host can be serialized (see
        ``_download_file``) without serializing every subsequent request to that host.
        """
        data_dict = None
        parse_result = parse.urlparse(url)
        is_opendap = parse_result.netloc.startswith('opendap')
        method = 'post' if is_opendap else 'get'
        new_url = url
        if is_opendap:  # remove the query params from the URL and convert to dict
            new_url = parse.urlunparse(parse_result._replace(query=''))
            data_dict = dict(parse.parse_qsl(parse.urlsplit(url).query))
        headers = {'Accept-Encoding': 'identity'}
        # Keep staging on the destination filesystem so publication is atomic.
        with tempfile.TemporaryDirectory(
            dir=os.path.dirname(os.path.abspath(filename)), prefix='.harmony-'
        ) as directory:
            temporary_filename = os.path.join(directory, 'download')
            with getattr(session, method)(
                new_url,
                data=data_dict,
                stream=True,
                headers=headers,
                timeout=self.download_timeout,
            ) as r:
                # An error response must not be written as if it were data.
                r.raise_for_status()
                # Use normal file creation permissions while keeping partial
                # transfers private inside the temporary directory.
                with open(temporary_filename, 'wb') as f:
                    shutil.copyfileobj(r.raw, f, length=chunksize)
            try:
                shutil.copymode(filename, temporary_filename)
            except FileNotFoundError:
                pass
            os.replace(temporary_filename, filename)
        if verbose:
            print(filename)

    def _download_file(self, url: str, directory: str = '', overwrite: bool = False) -> str:
        """Downloads data, saves it to a file, and returns the filename.

        Performance should be close to native with an appropriate chunk size. This can be changed
        via environment variable DOWNLOAD_CHUNK_SIZE.

        Filenames are automatically determined by using the latter portion of the provided URL
        and will be prefixed by the item id generated by Harmony when data was transformed
        from the original.

        Args:
            url: The location (URL) of the file to be downloaded
            directory: Optional. If specified, saves files there. Saves files to the current
            working directory by default.
            overwrite: If True, will overwrite a local file that shares a filename with the
            downloaded file. Defaults to False. If you're seeing malformed data or truncated
            files from incomplete downloads, set overwrite to True.

        Returns:
            The filename and path.
        """
        chunksize = int(self.config.DOWNLOAD_CHUNK_SIZE)
        session = self._session()
        filename = self.get_download_filename_from_url(url)

        if directory:
            filename = os.path.join(directory, filename)

        verbose_env = os.getenv('VERBOSE', 'TRUE')
        verbose = bool(verbose_env and verbose_env.upper() == 'TRUE')
        if not overwrite and os.path.isfile(filename):
            if verbose:
                print(filename)
            return filename

        host = parse.urlparse(url).hostname
        if host in self._authenticated_hosts:
            self._fetch_and_save_file(session, url, filename, chunksize, verbose)
        else:
            # The first request to a not-yet-seen host has to complete EDL authentication
            # with multiple redirects and saving cookies before it can download data. That
            # isn't safe to run concurrently: a second request racing through it on the same
            # session can invalidate the first request's in-flight authorization code/state,
            # surfacing as a 400 from Harmony's /oauth2/redirect callback. So the first
            # request per host is serialized here; once it succeeds, the host is marked
            # authenticated and every later request (including ones that were waiting
            # on this lock) proceeds concurrently as normal.
            with self._host_lock(host):
                if host not in self._authenticated_hosts:
                    self._fetch_and_save_file(session, url, filename, chunksize, verbose)
                    self._authenticated_hosts.add(host)
                    return filename
            # Host became authenticated while we were waiting for the lock above.
            self._fetch_and_save_file(session, url, filename, chunksize, verbose)
        return filename

    def job_status_message(self, job_id: str) -> str:
        """Extract the job status and message from job results.

        Blocks until the Harmony job is done processing.

        Args:
            job_id: UUID string for the job you wish to interrogate.

        Returns:
            the job status and message.

        :raises
            Exception: This can happen if an invalid job_id is provided or Harmony services
            can't be reached.
        """
        data = self.result_json(job_id)
        return data['status'], data['message']

    def download(self, url: str, directory: str = '', overwrite: bool = False) -> Future:
        """Downloads data and saves it to a file asynchronously.

        Args:
            url: The location (URL) of the file to be downloaded
            directory: Optional. If specified, saves files there. Saves files to the current
            working directory by default.
            overwrite: If True, will overwrite a local file that shares a filename with the
            downloaded file. Defaults to False. If you're seeing malformed data or truncated
            files from incomplete downloads, set overwrite to True.

        Returns:
            A Future that resolves to the full path to the downloaded file. Call
            ``.result()`` on the Future to block until the download completes and
            retrieve the file path.

        Example:
            >>> future = client.download(url, directory='/tmp', overwrite=True)
            >>> filename = future.result()  # blocks until download completes
        """
        if url.endswith('zarr'):
            raise self.zarr_download_exception
        future = self.executor.submit(self._download_file, url, directory, overwrite)
        return future

    def download_all(
        self, job_id_or_result_json: Union[str, dict], directory: str = '', overwrite: bool = False
    ) -> Generator[Future, None, None]:
        """Using a job_id, fetches all the data files from a finished job.

        This method is a **generator** that yields ``concurrent.futures.Future`` objects,
        one per file to be downloaded. The downloads are submitted to a thread-pool
        executor lazily as the generator is consumed.

        .. warning::
            Calling ``download_all()`` without consuming the generator (e.g. via
            ``list()`` or a ``for`` loop) will **not** download any files. The
            generator must be iterated for downloads to be submitted.

        Call the ``result()`` method on each Future to block until that file's
        download is complete. When finished, the Future will return the filename
        (with path).

        Files are downloaded by an executor backed by a thread pool. Number of threads in the
        thread pool can be specified with the environment variable NUM_REQUESTS_WORKERS.

        Performance should be close to native with an appropriate chunk size. This can be changed
        via environment variable ``DOWNLOAD_CHUNK_SIZE``.

        Filenames are automatically determined by using the latter portion of the provided URL.

        Will wait for an unfinished job to finish before downloading.

        Args:
            job_id_or_result_json: UUID string for the job, or a result-json dict,
            for the job whose files you wish to download.
            directory: Optional. If specified, saves files there. Saves files to the current
            working directory by default.
            overwrite: If True, will overwrite a local file that shares a filename with the
            downloaded file. Defaults to False. If you're seeing malformed data or truncated
            files from incomplete downloads, set overwrite to True.

        Yields:
            Future: A ``concurrent.futures.Future`` for each file being downloaded.
            Each Future resolves to the filename (with path) of the downloaded file.

        Example:
            >>> # Consume the generator to submit all downloads, then wait for completion
            >>> futures = list(client.download_all(job_id, directory='/tmp'))
            >>> file_names = [f.result() for f in futures]
        """
        if isinstance(job_id_or_result_json, str):
            try:
                num_files = 0
                for url in self.result_urls(job_id_or_result_json, show_progress=False) or []:
                    num_files += 1
                    if url.endswith('zarr'):
                        raise self.zarr_download_exception
                    yield self.executor.submit(self._download_file, url, directory, overwrite)

                if num_files == 0:
                    job_id = job_id_or_result_json
                    print(f'\nThere is no file to download for job {job_id}.', file=sys.stderr)
                    status, message = self.job_status_message(job_id)
                    print(
                        f'\nJob {job_id} status is {status} with message: {message}.',
                        file=sys.stderr,
                    )
            except ProcessingFailedException:
                print(
                    f'\nJob {job_id_or_result_json} status is failed. There is no file to '
                    'download.',
                    file=sys.stderr,
                )
        else:
            for link in job_id_or_result_json.get('links', []):
                if link['rel'] == 'data':
                    url = link['href']
                    if url.endswith('zarr'):
                        raise self.zarr_download_exception
                    yield self.executor.submit(self._download_file, url, directory, overwrite)

    def _download_job_files(
        self, job_id: str, directory: str = '', overwrite: bool = False
    ) -> List[Future]:
        """Blocks until the given job finishes processing, then submits downloads for all of
        its output files.

        Args:
            job_id: UUID string for the job whose output files should be downloaded.
            directory: Optional. If specified, saves files there. Saves files to the current
            working directory by default.
            overwrite: If True, will overwrite a local file that shares a filename with the
            downloaded file. Defaults to False.

        Returns:
            A list of Futures, each of which will return the filename (with path) for one of
            the job's output files.
        """
        return list(self.download_all(job_id, directory, overwrite))

    def download_batch(
        self,
        job_ids: List[str],
        directory: str = '',
        overwrite: bool = False,
        combine_csv: Optional[str] = None,
        include_job_id: bool = False,
    ) -> Union[Mapping[str, List[Future]], CombinedCsvResult]:
        """Downloads the output files for a batch of jobs.

        Each job's outputs are resolved and downloaded the same way as ``download_all()``,
        but jobs in the batch are waited on and downloaded concurrently rather than one at a
        time. As with ``download_all()``, this call blocks until each job finishes
        processing, but the actual file downloads happen asynchronously via the returned
        Futures.

        It's safe to pass job IDs regardless of status (e.g. the full batch passed to
        ``wait_for_batch()``, not just its successful ones) — a job with no output files,
        whatever its status, simply maps to an empty list rather than raising.

        When ``combine_csv`` is given, the jobs' outputs must all be CSV files. Instead of
        saving one file per output, this call waits for every download to finish and
        combines them into a single CSV file named ``combine_csv``, using
        ``harmony.util.combine_csv_files()``. Rows are written in ``job_ids`` order, and the
        individual output files are not kept. A job with no output files contributes no
        rows, so its job ID is printed in a warning and returned in
        ``CombinedCsvResult.job_ids_without_outputs``.

        Args:
            job_ids: The Harmony Job IDs to download outputs for.
            directory: Optional. If specified, saves files there. Saves files to the current
            working directory by default.
            overwrite: If True, will overwrite a local file that shares a filename with the
            downloaded file. Defaults to False.
            combine_csv: Optional. The filename of a single CSV file to combine all the
            jobs' CSV outputs into, saved in ``directory``.
            include_job_id: Optional. Only used with ``combine_csv``. If True, adds a
            ``job_id`` column as the combined file's first column, holding the ID of the job
            each row came from. Defaults to False.

        Returns:
            A dict mapping each job ID to a list of Futures, each of which will return the
            filename (with path) for one of that job's output files. A job with no output
            files (e.g. one that failed) maps to an empty list.

            If ``combine_csv`` is given, a ``CombinedCsvResult`` with the filename (with
            path) of the combined CSV file and the IDs of the jobs that had no output files.

        :raises
            FileExistsError: If ``combine_csv`` is given, the combined file already exists
            and ``overwrite`` is False.
            ValueError: If ``include_job_id`` is True without ``combine_csv``, or
            ``combine_csv`` is given and any job output is not a CSV file, or
            ``include_job_id`` is True and a job output already has a ``job_id`` column.
        """
        if include_job_id and not combine_csv:
            raise ValueError('include_job_id requires combine_csv.')
        if combine_csv:
            return self._download_batch_as_combined_csv(
                job_ids, directory, overwrite, combine_csv, include_job_id
            )

        futures_by_job_id = {
            job_id: self.executor.submit(self._download_job_files, job_id, directory, overwrite)
            for job_id in job_ids
        }
        return {job_id: future.result() for job_id, future in futures_by_job_id.items()}

    def _download_batch_as_combined_csv(
        self,
        job_ids: List[str],
        directory: str,
        overwrite: bool,
        combine_csv: str,
        include_job_id: bool,
    ) -> CombinedCsvResult:
        """Downloads the CSV outputs for a batch of jobs and combines them into one CSV file.

        Args:
            job_ids: The Harmony Job IDs to download outputs for.
            directory: The directory to save the combined CSV file in, or '' for the current
            working directory.
            overwrite: If True, will overwrite an existing file named ``combine_csv``.
            combine_csv: The filename of the combined CSV file.
            include_job_id: If True, adds a ``job_id`` column as the combined file's first
            column.

        Returns:
            The filename (with path) of the combined CSV file and the IDs of the jobs that had
            no output files.
        """
        filename = os.path.join(directory, combine_csv) if directory else combine_csv
        if not overwrite and os.path.isfile(filename):
            raise FileExistsError(
                f'{filename} already exists. Set overwrite to True to replace it.'
            )

        # Download the individual outputs next to the combined file, then publish the
        # combined file atomically and discard the individual outputs. Each job gets its own
        # staging directory so outputs with the same filename can't overwrite each other.
        with tempfile.TemporaryDirectory(
            dir=os.path.dirname(os.path.abspath(filename)), prefix='.harmony-'
        ) as staging_directory:
            futures_by_job_id = {}
            for index, job_id in enumerate(dict.fromkeys(job_ids)):
                job_directory = os.path.join(staging_directory, str(index))
                os.mkdir(job_directory)
                futures_by_job_id[job_id] = self.executor.submit(
                    self._download_job_files, job_id, job_directory, True
                )
            output_filenames = []
            output_job_ids = []
            job_ids_without_outputs = []
            for job_id, job_future in futures_by_job_id.items():
                futures = job_future.result()
                if not futures:
                    job_ids_without_outputs.append(job_id)
                for future in futures:
                    output_filenames.append(future.result())
                    output_job_ids.append(job_id)
            non_csv_outputs = [
                os.path.basename(output_filename)
                for output_filename in output_filenames
                if not output_filename.lower().endswith('.csv')
            ]
            if non_csv_outputs:
                raise ValueError(
                    'combine_csv requires every job output to be a CSV file, but these are '
                    f'not: {", ".join(non_csv_outputs)}'
                )
            temporary_filename = os.path.join(staging_directory, 'combined')
            if include_job_id:
                try:
                    combine_csv_files(
                        output_filenames,
                        temporary_filename,
                        id_column='job_id',
                        ids=output_job_ids,
                    )
                except ValueError as e:
                    raise ValueError(
                        'A job output already has a job_id column. Set include_job_id to '
                        'False to combine the outputs without adding one.'
                    ) from e
            else:
                combine_csv_files(output_filenames, temporary_filename)
            os.replace(temporary_filename, filename)

        if job_ids_without_outputs:
            print(
                f'\n{len(job_ids_without_outputs)} of {len(futures_by_job_id)} jobs had no '
                f'output files, so {filename} has no rows for them: '
                f'{", ".join(job_ids_without_outputs)}',
                file=sys.stderr,
            )
        return CombinedCsvResult(filename, job_ids_without_outputs)

    def download_intermediate_files(
        self,
        job_id: str,
        work_items: List[int],
        include_inputs: bool = True,
        include_outputs: bool = True,
        directory: str = '',
        overwrite: bool = False,
    ) -> Iterator[Future]:
        """Resolve and download the intermediate input and/or output files for
        one or more of a job's workItems.

        This helper resolves these files via the steps endpoint and
        downloads them using the same mechanism as ``download_all``.

        To prevent accidental download of many files, this helper
        limits the number of files to ``MAX_INTERMEDIATE_FILE_DOWNLOADS`` (50).

        Args:
            job_id: UUID string for the job whose intermediate files you want.
            work_items: A non-empty list of work item ids to retrieve files from.
            include_inputs: Whether to download each work item's input files. Defaults to True.
            include_outputs: Whether to download each work item's output files. Defaults to True.
            directory: Optional. If specified, location for downloaded files.
                Defaults to the current working directory.
            overwrite: If True, overwrites a local file that shares a filename with the downloaded
                file. Defaults to False (a duplicate filename is not downloaded again.).

        Returns:
            A iterator of Futures, each of which resolves to the filename (with path) of a
            downloaded file.

        Raises:
            ValueError: If ``work_items`` is empty or if neither ``include_inputs`` nor
                ``include_outputs`` is True.

        """
        if not work_items:
            raise ValueError('work_items must contain at least one work item id.')
        if not include_inputs and not include_outputs:
            raise ValueError('At least one of include_inputs or include_outputs must be True.')

        request = StepsRequest(job_id=job_id, work_item=work_items, resolve_files=True)
        response = self.submit(request)

        urls = []
        seen = set()
        for step in response.get('steps', []):
            for work_item in step.get('workItems', []):
                files = []
                if include_inputs:
                    files += work_item.get('inputFiles', [])
                if include_outputs:
                    files += work_item.get('outputFiles', [])
                for url in files:
                    if url == PRIVATE_FILE_LOCATION or url in seen:
                        continue
                    seen.add(url)
                    urls.append(url)

        if len(urls) > MAX_INTERMEDIATE_FILE_DOWNLOADS:
            print(
                f'\nFound {len(urls)} intermediate files; downloading the first '
                f'{MAX_INTERMEDIATE_FILE_DOWNLOADS}. To download all of them, '
                'resolve the files with a StepsRequest and pass each URL to download().',
                file=sys.stderr,
            )
            urls = urls[:MAX_INTERMEDIATE_FILE_DOWNLOADS]

        for url in urls:
            yield self.download(url, directory, overwrite)

    def iterator(self, job_id: str, directory: str = '', overwrite: bool = False) -> Iterator:
        """Create an iterator that will poll for data in the background and download it as
        it is available and requested via `next()`.

        Each iteration returns a dictionary, or `None` when all granules have been iterated.
        The dictionary has the following form:

        .. code-block:: python

            {
                'path': Future
                'bbox': BBox object containing the bounding box for the granule,
                'temporal': {
                    'start': '2020-01-11T14:00:00.000Z',
                    'end': '2020-01-11T15:59:59.000Z'
                }
            }

        The Future resolves to the path to the downloaded file.

        If the job is paused and all processed granules have already been returned in
        the iteration, the status returned will be GranuleStatus.PAUSED until the job
        is resumed.

        If the job fails during iteration then calls to `next` will raise an exception.
        Note that this is not true if the job completed with errors, in which case specific
        granules may return errors, but no exception is raised. This allows the caller
        to retrieve any granules that were successfully processed.

        Note: if a job gets stuck in the 'running' state, this iterator will happily wait
        forever re-checking the status page periodically.

        Args:
            job_id: UUID string for the job you wish to interrogate.
            directory: Optional. If specified, saves files there. Saves files to the current
            working directory by default.
            overwrite: If True, will overwrite a local file that shares a filename with the
            downloaded file. Defaults to False. If you're seeing malformed data or truncated
            files from incomplete downloads, set overwrite to True.

        Returns:
            An Iterator that can be used to iterate over the granule results from a job
        """
        GET_JSON_RETRY_LIMIT = int(os.getenv('GET_JSON_RETRY_LIMIT', 3))
        GET_JSON_RETRY_SLEEP = float(os.getenv('GET_JSON_RETRY_SLEEP', 1.0))
        next_url = self._status_url(job_id)

        # index used to keep track of where we are in the data links if the page gets reloaded
        # so we don't pull the same granule more than once
        # NOTE: this relies on the link order being preserved when the harmony job status page
        # is reloaded and new links are added.
        current_page_granule_count = 0

        while next_url:
            self_url = next_url
            last_pull_time = datetime.now()
            response = None
            get_json_try_count = 0
            # work around for occasional failures in the status page
            while not response:
                try:
                    response = self._get_json(next_url)
                except BaseException:
                    response = None
                    get_json_try_count += 1
                    if get_json_try_count < GET_JSON_RETRY_LIMIT:
                        time.sleep(GET_JSON_RETRY_SLEEP)
                    else:
                        raise Exception('Failed to get or parse job status page')

            next_url = None
            status = response.get('status')
            if status == 'failed':
                raise Exception(response.get('message'))

            links = response.get('links', [])
            link_index = 0
            for link in links:
                if link['rel'] == 'data':
                    link_index += 1
                    if link_index > current_page_granule_count:
                        current_page_granule_count = link_index
                        future = self.download(link['href'], directory, overwrite)
                        bbox = link['bbox']
                        temporal = link['temporal']
                        yield {
                            'path': future,
                            'bbox': BBox(bbox[0], bbox[1], bbox[2], bbox[3]),
                            'temporal': temporal,
                        }
                elif link['rel'] == 'next':
                    next_url = link['href']

            if not next_url:
                # no 'next' link means either we are done or we need to reload this page to
                # get more results
                if status in {'successful', 'paused', 'canceled', 'complete_with_errors'}:
                    # we are done ('failed' case is already handled above by raising an exception)
                    if status == 'paused':
                        print('Job is paused. Resume to continue processing.')
                    return None
                else:
                    # reload the page to see if status has changed and/or more granules are
                    # available
                    next_url = self_url
                    # might need to sleep for a bit to avoid overwhelming Harmony
                    delta_time_since_last_pull = datetime.now() - last_pull_time
                    seconds_since_last_pull = delta_time_since_last_pull.total_seconds()
                    if seconds_since_last_pull < self.check_interval:
                        time.sleep(self.check_interval - seconds_since_last_pull)
            else:
                # reset the index for the links since we are going to load a new page
                link_index = 0
                current_page_granule_count = 0

    def stac_catalog_url(
        self, job_id: str, show_progress: bool = False, link_type: LinkType = LinkType.https
    ) -> str:
        """Extract the STAC catalog URL from job results.

        Blocks until the Harmony job is done processing.

        Args:
            job_id: UUID string for the job you wish to interrogate.
            show_progress: Whether a progress bar should show via stdout.
            link_type: The type of link to output, s3:// or https://

        Returns:
            A STAC catalog URL.

        :raises
            Exception: This can happen if an invalid job_id is provided or Harmony services
            can't be reached.
        """
        data = self.result_json(job_id, show_progress, link_type)

        for link in data.get('links', []):
            if link['rel'] == 'stac-catalog-json':
                return f'{link["href"]}?linktype={link_type.value}'

        return None

    def read_text(self, url: str) -> str:
        """Uses the harmony-py Client session to fetch a URL.

        Args:
            url: A URL, such as one from stac_catalog_url().

        Returns:
            The response text.

        :raises Exception: Can occur on malformed or unreachable URLs.
        """
        response = self._session().get(url)
        if not response.ok:
            response.raise_for_status()
        return response.text

    def aws_credentials(self) -> dict:
        """Retrieve temporary AWS credentials for retrieving data in S3.

        Returns:
            A python dict containing ``aws_access_key_id``, ``aws_secret_access_key``, and
            ``aws_session_token``.

        :raises Exception: Can raise when e.g. server is unreachable.
        """
        response = self._session().get(self._cloud_access_url())
        if not response.ok:
            response.raise_for_status()
        cloud_access = response.json()
        creds = {
            'aws_access_key_id': cloud_access['AccessKeyId'],
            'aws_secret_access_key': cloud_access['SecretAccessKey'],
            'aws_session_token': cloud_access['SessionToken'],
        }
        return creds
