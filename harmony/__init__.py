from importlib.metadata import version, PackageNotFoundError

try:
    __version__ = version('harmony-py')
except PackageNotFoundError:  # running from a source tree that was never installed
    __version__ = '0.0.0+unknown'

from harmony.config import Environment
from harmony.request import (
    BBox,
    WKT,
    Radius,
    Collection,
    LinkType,
    Dimension,
    Request,
    CapabilitiesRequest,
    AddLabelsRequest,
    DeleteLabelsRequest,
    JobsRequest,
    StepsRequest,
)
from harmony.client import BatchStatus, BatchSubmissionException, Client, CombinedCsvResult
from harmony.util import combine_csv_files, s3_components
