"""COMBINE archive (OMEX) support.

A COMBINE archive is a single file which bundles everything belonging to a
modeling project: models (SBML, CellML), simulation experiments (SED-ML), data,
figures and documentation. It is a ZIP container with a `manifest.xml` at its
root listing every file together with its format, given as an identifiers.org
URI rather than guessed from the file suffix.

This module provides three classes:

- `Omex`: the archive; reading, writing and access to its files
- `Manifest`: the entries of the archive, i.e., the `manifest.xml`
- `ManifestEntry`: a single file with `location`, `format` and `master`

and two errors:

- `PasswordError`: a `ValueError` for a wrong or missing password
- `ConcurrentUseError`: a `RuntimeError` for one archive used by two threads

Example:
    Read an existing archive and list the SBML models it contains:

    ```python
    from pathlib import Path
    from pymetadata.omex import Omex

    omex = Omex.from_omex(Path("archive.omex"))
    for entry in omex.entries_by_format("sbml"):
        print(entry.location, omex.get_path(entry.location))
    ```

    Create an archive from single files:

    ```python
    from pymetadata.omex import EntryFormat, ManifestEntry, Omex

    omex = Omex()
    omex.add_entry(
        entry_path=Path("model.xml"),
        entry=ManifestEntry(
            location="./model.xml", format=EntryFormat.SBML_L3V2, master=True
        ),
    )
    omex.to_omex(Path("archive.omex"))
    ```

Encrypted archives can be read by passing a password; writing encrypted archives
is not supported. Manipulation of OMEX metadata is not supported.

References:
    Bergmann FT, Adams R, Moodie S, Cooper J, Glont M, Golebiewski M, Hucka M,
    Laibe C, Miller AK, Nickerson DP, Olivier BG, Rodriguez N, Sauro HM,
    Scharm M, Soiland-Reyes S, Waltemath D, Yvon F, Le Novere N.
    COMBINE archive and OMEX format: one file to share all information to
    reproduce a modeling project. BMC Bioinformatics. 2014;15(1):369.
    https://doi.org/10.1186/s12859-014-0369-z

    Bergmann FT, Rodriguez N, Le Novere N. COMBINE Archive Specification
    Version 1. J Integr Bioinform. 2015;12(2):261.
    https://doi.org/10.2390/biecoll-jib-2015-261
"""

import errno
import logging
import os
import pprint
import re
import shutil
import tempfile
import threading
import weakref
import xml.etree.ElementTree as ET
import zipfile
from enum import Enum
from pathlib import Path, PurePosixPath
from types import TracebackType
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse
from xml.sax.saxutils import quoteattr

from pydantic import BaseModel, ConfigDict, PrivateAttr, field_validator

from pymetadata._core_bridge import (
    DERIVED_LOCATIONS,
    ConcurrentUseError,
    PasswordError,
    declares_manifest,
    entries_for_archive,
    has_bytes,
    materialize,
    open_archive,
    write_archive_to_path,
)
from pymetadata._files import set_regular_file_mode
from pymetadata.webservices.webservice import get_session

if TYPE_CHECKING:
    from pymetadata_core import Archive

logger = logging.getLogger(__name__)


__all__ = [
    "ConcurrentUseError",
    "EntryFormat",
    "Manifest",
    "ManifestEntry",
    "Omex",
    "PasswordError",
]


IDENTIFIERS_PREFIX = "http://identifiers.org/combine.specifications/"
PURL_PREFIX = "https://purl.org/NET/mediatypes/"

#: compression methods the specification allows for a member of an archive
_ALLOWED_METHODS = frozenset({zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED})


class EntryFormat(str, Enum):
    """Format URIs used in the `manifest.xml`.

    COMBINE specifications (SBML, SED-ML, CellML, SBGN, BioPAX, OMEX metadata,
    FROG results) are identified by `http://identifiers.org/combine.specifications/*`
    URIs, all other files by their media type via `https://purl.org/NET/mediatypes/*`.
    Where a specification is versioned, both the generic and the level and
    version specific term exist, e.g., `SBML` and `SBML_L3V2`.
    """

    OMEX = IDENTIFIERS_PREFIX + "omex"
    OMEX_MANIFEST = IDENTIFIERS_PREFIX + "omex-manifest"
    OMEX_METADATA = IDENTIFIERS_PREFIX + "omex-metadata"

    SBML = IDENTIFIERS_PREFIX + "sbml"
    SBML_L1V1 = (IDENTIFIERS_PREFIX + "sbml.level-1.version-1",)
    SBML_L1V2 = (IDENTIFIERS_PREFIX + "sbml.level-1.version-2",)
    SBML_L2V1 = IDENTIFIERS_PREFIX + "sbml.level-2.version-1"
    SBML_L2V2 = IDENTIFIERS_PREFIX + "sbml.level-2.version-2"
    SBML_L2V3 = IDENTIFIERS_PREFIX + "sbml.level-2.version-3"
    SBML_L2V4 = IDENTIFIERS_PREFIX + "sbml.level-2.version-4"
    SBML_L2V5 = IDENTIFIERS_PREFIX + "sbml.level-2.version-5"
    SBML_L3V1 = IDENTIFIERS_PREFIX + "sbml.level-3.version-1"
    SBML_L3V2 = IDENTIFIERS_PREFIX + "sbml.level-3.version-2"

    SEDML = IDENTIFIERS_PREFIX + "sed-ml"
    SEDML_L1V1 = IDENTIFIERS_PREFIX + "sed-ml.level-1.version-1"
    SEDML_L1V2 = IDENTIFIERS_PREFIX + "sed-ml.level-1.version-2"
    SEDML_L1V3 = IDENTIFIERS_PREFIX + "sed-ml.level-1.version-3"
    SEDML_L1V4 = IDENTIFIERS_PREFIX + "sed-ml.level-1.version-4"

    BIOPAX = IDENTIFIERS_PREFIX + "biopax"
    CELLML = IDENTIFIERS_PREFIX + "cellml"
    SBGN = IDENTIFIERS_PREFIX + "sbgn"
    SBGN_PD = IDENTIFIERS_PREFIX + "sbgn.pd"

    FROG_JSON_V1 = IDENTIFIERS_PREFIX + "frog-json-version-1"
    FROG_METADATA_V1 = IDENTIFIERS_PREFIX + "frog-metadata-version-1"
    FROG_OBJECTIVE_V1 = IDENTIFIERS_PREFIX + "frog-objective-version-1"
    FROG_FVA_V1 = IDENTIFIERS_PREFIX + "frog-fva-version-1"
    FROG_GENEDELETION_V1 = IDENTIFIERS_PREFIX + "frog-genedeletion-version-1"
    FROG_REACTIONDELETION_V1 = IDENTIFIERS_PREFIX + "frog-reactiondeletion-version-1"

    MARKDOWN = PURL_PREFIX + "text/x-markdown"
    PLAIN = PURL_PREFIX + "text/plain"
    XML = PURL_PREFIX + "application/xml"
    RDF = PURL_PREFIX + "application/xml"
    OWL = PURL_PREFIX + "application/xml"
    SCI = PURL_PREFIX + "application/x-scilab"
    XPP = PURL_PREFIX + "text/plain"
    SEDX = PURL_PREFIX + "application/x-sed-ml-archive"
    ANTIMONY = PURL_PREFIX + "text/plain"

    H323 = PURL_PREFIX + "text/h323"
    ACX = PURL_PREFIX + "application/internet-property-stream"
    AI = PURL_PREFIX + "application/postscript"
    AIF = PURL_PREFIX + "audio/x-aiff"
    AIFC = PURL_PREFIX + "audio/x-aiff"
    AIFF = PURL_PREFIX + "audio/x-aiff"
    ASF = PURL_PREFIX + "video/x-ms-asf"
    ASR = PURL_PREFIX + "video/x-ms-asf"
    ASX = PURL_PREFIX + "video/x-ms-asf"
    AU = PURL_PREFIX + "audio/basic"
    AVI = PURL_PREFIX + "video/x-msvideo"
    AXS = PURL_PREFIX + "application/olescript"
    BAS = PURL_PREFIX + "text/plain"
    BCPIO = PURL_PREFIX + "application/x-bcpio"
    BIN = PURL_PREFIX + "application/octet-stream"
    BMP = PURL_PREFIX + "image/bmp"
    C = PURL_PREFIX + "text/plain"
    CAT = PURL_PREFIX + "application/vnd.ms-pkiseccat"
    CDF = PURL_PREFIX + "application/x-cdf"
    CER = PURL_PREFIX + "application/x-x509-ca-cert"
    CLP = PURL_PREFIX + "application/x-msclip"
    CMX = PURL_PREFIX + "image/x-cmx"
    COD = PURL_PREFIX + "image/cis-cod"
    COPASI = PURL_PREFIX + "application/x-copasi"
    CPIO = PURL_PREFIX + "application/x-cpio"
    CPS = PURL_PREFIX + "application/x-copasi"
    CRD = PURL_PREFIX + "application/x-mscardfile"
    CRL = PURL_PREFIX + "application/pkix-crl"
    CRT = PURL_PREFIX + "application/x-x509-ca-cert"
    CSH = PURL_PREFIX + "application/x-csh"
    CSS = PURL_PREFIX + "text/css"
    CSV = PURL_PREFIX + "text/csv"
    DCR = PURL_PREFIX + "application/x-director"
    DER = PURL_PREFIX + "application/x-x509-ca-cert"
    DIR = PURL_PREFIX + "application/x-director"
    DLL = PURL_PREFIX + "application/x-msdownload"
    DMS = PURL_PREFIX + "application/octet-stream"
    DOC = PURL_PREFIX + "application/msword"
    DOCKERFILE = PURL_PREFIX + "text/x-dockerfile"
    DOCX = PURL_PREFIX + "application/msword"
    DOT = PURL_PREFIX + "application/msword"
    DVI = PURL_PREFIX + "application/x-dvi"
    DXR = PURL_PREFIX + "application/x-director"
    EPS = PURL_PREFIX + "application/postscript"
    ETX = PURL_PREFIX + "text/x-setext"
    EVY = PURL_PREFIX + "application/envoy"
    EXE = PURL_PREFIX + "application/octet-stream"
    FIF = PURL_PREFIX + "application/fractals"
    FLR = PURL_PREFIX + "x-world/x-vrml"
    GIF = PURL_PREFIX + "image/gif"
    GTAR = PURL_PREFIX + "application/x-gtar"
    GZ = PURL_PREFIX + "application/x-gzip"
    H = PURL_PREFIX + "text/plain"
    HDF = PURL_PREFIX + "application/x-hdf"
    H5 = PURL_PREFIX + "application/x-hdf"
    HLP = PURL_PREFIX + "application/winhlp"
    HQT = PURL_PREFIX + "application/mac-binhex40"
    HTA = PURL_PREFIX + "application/hta"
    HTC = PURL_PREFIX + "text/x-component"
    HTM = PURL_PREFIX + "text/html"
    HTML = PURL_PREFIX + "text/html"
    HTT = PURL_PREFIX + "text/webviewhtml"
    ICO = PURL_PREFIX + "image/x-icon"
    IEF = PURL_PREFIX + "image/ief"
    III = PURL_PREFIX + "application/x-iphone"
    INS = PURL_PREFIX + "application/x-internet-signup"
    ISP = PURL_PREFIX + "application/x-internet-signup"
    JFIF = PURL_PREFIX + "image/pipeg"
    JPE = PURL_PREFIX + "image/jpeg"
    JPEG = PURL_PREFIX + "image/jpeg"
    JPG = PURL_PREFIX + "image/jpeg"
    JS = PURL_PREFIX + "application/x-javascript"
    LATEX = PURL_PREFIX + "application/x-latex"
    LHA = PURL_PREFIX + "application/octet-stream"
    LSF = PURL_PREFIX + "video/x-la-asf"
    LSX = PURL_PREFIX + "video/x-la-asf"
    LZH = PURL_PREFIX + "application/octet-stream"
    M = PURL_PREFIX + "application/x-matlab"
    MAT = PURL_PREFIX + "application/x-matlab-data"
    M13 = PURL_PREFIX + "application/x-msmediaview"
    M14 = PURL_PREFIX + "application/x-msmediaview"
    M3U = PURL_PREFIX + "audio/x-mpegurl"
    MAN = PURL_PREFIX + "application/x-troff-man"
    MDB = PURL_PREFIX + "application/x-msaccess"
    ME = PURL_PREFIX + "application/x-troff-me"
    MHT = PURL_PREFIX + "message/rfc822"
    MHTML = PURL_PREFIX + "message/rfc822"
    MID = PURL_PREFIX + "audio/mid"
    MNY = PURL_PREFIX + "application/x-msmoney"
    MOV = PURL_PREFIX + "video/quicktime"
    MOVIE = PURL_PREFIX + "video/x-sgi-movie"
    MP2 = PURL_PREFIX + "video/mpeg"
    MP3 = PURL_PREFIX + "audio/mpeg"
    MP4 = PURL_PREFIX + "video/mpeg"
    MPE = PURL_PREFIX + "video/mpeg"
    MPEG = PURL_PREFIX + "video/mpeg"
    MPG = PURL_PREFIX + "video/mpeg"
    MPP = PURL_PREFIX + "application/vnd.ms-project"
    MPV2 = PURL_PREFIX + "video/mpeg"
    MS = PURL_PREFIX + "application/x-troff-ms"
    MVB = PURL_PREFIX + "application/x-msmediaview"
    NWS = PURL_PREFIX + "message/rfc822"
    ODA = PURL_PREFIX + "application/oda"
    ONNX = PURL_PREFIX + "application/onnx"
    P10 = PURL_PREFIX + "application/pkcs10"
    P12 = PURL_PREFIX + "application/x-pkcs12"
    P7B = PURL_PREFIX + "application/x-pkcs7-certificates"
    P7C = PURL_PREFIX + "application/x-pkcs7-mime"
    P7M = PURL_PREFIX + "application/x-pkcs7-mime"
    P7R = PURL_PREFIX + "application/x-pkcs7-certreqresp"
    P7S = PURL_PREFIX + "application/x-pkcs7-signature"
    PBM = PURL_PREFIX + "image/x-portable-bitmap"
    PDF = PURL_PREFIX + "application/pdf"
    PFX = PURL_PREFIX + "application/x-pkcs12"
    PGM = PURL_PREFIX + "image/x-portable-graymap"
    PKL = PURL_PREFIX + "application/octet-stream"
    PKO = PURL_PREFIX + "application/ynd.ms-pkipko"
    PMA = PURL_PREFIX + "application/x-perfmon"
    PMC = PURL_PREFIX + "application/x-perfmon"
    PML = PURL_PREFIX + "application/x-perfmon"
    PMR = PURL_PREFIX + "application/x-perfmon"
    PMW = PURL_PREFIX + "application/x-perfmon"
    PNG = PURL_PREFIX + "image/png"
    PNW = PURL_PREFIX + "image/x-portable-anymap"
    POT = PURL_PREFIX + "application/vnd.ms-powerpoint"
    PPM = PURL_PREFIX + "image/x-portable-pixmap"
    PPS = PURL_PREFIX + "application/vnd.ms-powerpoint"
    PPT = PURL_PREFIX + "application/vnd.ms-powerpoint"
    PRF = PURL_PREFIX + "application/pics-rules"
    PS = PURL_PREFIX + "application/postscript"
    PUB = PURL_PREFIX + "application/x-mspublisher"
    PY = PURL_PREFIX + "application/x-python"
    QT = PURL_PREFIX + "video/quicktime"
    RA = PURL_PREFIX + "audio/x-pn-realaudio"
    RAM = PURL_PREFIX + "audio/x-pn-realaudio"
    RAS = PURL_PREFIX + "image/x-cmu-raster"
    RGB = PURL_PREFIX + "image/x-rgb"
    RMI = PURL_PREFIX + "audio/mid"
    ROFF = PURL_PREFIX + "application/x-troff"
    RTF = PURL_PREFIX + "application/rtf"
    RTX = PURL_PREFIX + "text/richtext"
    SCD = PURL_PREFIX + "application/x-msschedule"
    SCT = PURL_PREFIX + "text/scriptlet"
    SETPAY = PURL_PREFIX + "application/set-payment-initiation"
    SETREG = PURL_PREFIX + "application/set-registration-initiation"
    SH = PURL_PREFIX + "application/x-sh"
    SHAR = PURL_PREFIX + "application/x-shar"
    SIT = PURL_PREFIX + "application/x-stuffit"
    SND = PURL_PREFIX + "audio/basic"
    SPC = PURL_PREFIX + "application/x-pkcs7-certificates"
    SPL = PURL_PREFIX + "application/futuresplash"
    SRC = PURL_PREFIX + "application/x-wais-source"
    SST = PURL_PREFIX + "application/vnd.ms-pkicertstore"
    STL = PURL_PREFIX + "application/vnd.ms-pkistl"
    STM = PURL_PREFIX + "text/html"
    SVG = PURL_PREFIX + "image/svg+xml"
    SV4CPIO = PURL_PREFIX + "application/x-sv4cpio"
    SV4CRC = PURL_PREFIX + "application/x-sv4crc"
    SWF = PURL_PREFIX + "application/x-shockwave-flash"
    T = PURL_PREFIX + "application/x-troff"
    TAR = PURL_PREFIX + "application/x-tar"
    TCL = PURL_PREFIX + "application/x-tcl"
    TEX = PURL_PREFIX + "application/x-tex"
    TEXI = PURL_PREFIX + "application/x-texinfo"
    TEXINFO = PURL_PREFIX + "application/x-texinfo"
    TGZ = PURL_PREFIX + "application/x-compressed"
    TIF = PURL_PREFIX + "image/tiff"
    TIFF = PURL_PREFIX + "image/tiff"
    TR = PURL_PREFIX + "application/x-troff"
    TRM = PURL_PREFIX + "application/x-msterminal"
    TSV = PURL_PREFIX + "text/tab-separated-values"
    TXT = PURL_PREFIX + "text/plain"
    ULS = PURL_PREFIX + "text/iuls"
    USTAR = PURL_PREFIX + "application/x-ustar"
    VCF = PURL_PREFIX + "text/x-vcard"
    VCML = PURL_PREFIX + "application/x-vcell"
    VRML = PURL_PREFIX + "x-world/x-vrml"
    WAV = PURL_PREFIX + "audio/x-wav"
    WCM = PURL_PREFIX + "application/vnd.ms-works"
    WDB = PURL_PREFIX + "application/vnd.ms-works"
    WKS = PURL_PREFIX + "application/vnd.ms-works"
    WMF = PURL_PREFIX + "application/x-msmetafile"
    WPS = PURL_PREFIX + "application/vnd.ms-works"
    WRI = PURL_PREFIX + "application/x-mswrite"
    WRL = PURL_PREFIX + "x-world/x-vrml"
    WRZ = PURL_PREFIX + "x-world/x-vrml"
    XAF = PURL_PREFIX + "x-world/x-vrml"
    XBM = PURL_PREFIX + "image/x-xbitmap"
    XLA = PURL_PREFIX + "application/vnd.ms-excel"
    XLC = PURL_PREFIX + "application/vnd.ms-excel"
    XLM = PURL_PREFIX + "application/vnd.ms-excel"
    XLS = PURL_PREFIX + "application/vnd.ms-excel"
    XLSX = PURL_PREFIX + "application/vnd.ms-excel"
    XLT = PURL_PREFIX + "application/vnd.ms-excel"
    XLW = PURL_PREFIX + "application/vnd.ms-excel"
    XOF = PURL_PREFIX + "x-world/x-vrml"
    XPM = PURL_PREFIX + "image/x-xpixmap"
    XWD = PURL_PREFIX + "image/x-xwindowdump"
    YAML = PURL_PREFIX + "text/yaml"
    Z = PURL_PREFIX + "application/x-compress"
    ZIP = PURL_PREFIX + "application/zip"


#: format keys matching all level and version variants of a specification
_FORMAT_FAMILIES: dict[str, re.Pattern[str]] = {
    key: re.compile(rf"identifiers\.org/combine\.specifications[/:]{prefix}")
    for key, prefix in (("sbml", "sbml"), ("sedml", "sed"), ("sbgn", "sbgn"))
}


#: start tags in the head of `.xml` files and the corresponding format keys
_XML_ROOT_FORMATS: tuple[tuple[bytes, str], ...] = (
    (b"<sbml", "sbml"),
    (b"<sedML", "sedml"),
    (b"<cell", "cellml"),
    (b"<COPASI", "copasi"),
)


def _format_from_suffix_and_head(suffix: str, head: bytes) -> str:
    """Classify a file by its suffix and, for `.xml`, its first bytes.

    The start of `.xml` files is inspected to tell SBML, SED-ML, CellML and
    COPASI apart; for every other file the suffix decides.

    Args:
        suffix: lower case suffix without the dot, e.g., `xml`
        head: first bytes of the file, only inspected for `xml`

    Returns:
        The format URI, or the URI for an unknown media type if the format
        cannot be determined.
    """
    if suffix == "xml":
        for tag, format_key in _XML_ROOT_FORMATS:
            if tag in head:
                return Omex.lookup_format(format_key)

    return Omex.lookup_format(suffix)


def normalize_location(location: str) -> str:
    """Normalize the location of an entry in a COMBINE archive.

    Locations are relative POSIX paths starting with `./`, e.g.,
    `./models/model.xml`; the archive itself has the location `.`. A missing
    `./` prefix is added, backslashes are converted to slashes and empty or `.`
    path segments are removed.

    Args:
        location: location to normalize

    Returns:
        The normalized location.

    Raises:
        ValueError: if the location is empty, absolute or points outside of the
            archive, e.g., `../model.xml`
    """
    if not location:
        raise ValueError("Location of an archive entry must not be empty.")

    path = PurePosixPath(location.replace("\\", "/"))
    if path.is_absolute() or re.match(r"^[A-Za-z]:", location):
        raise ValueError(
            f"Locations must be relative paths in COMBINE archive, but location is "
            f"'{location}'."
        )
    if ".." in path.parts:
        raise ValueError(
            f"Locations must not point outside of the COMBINE archive, but location "
            f"is '{location}'."
        )

    return "./" + path.as_posix() if path.parts else "."


class ManifestEntry(BaseModel):
    """A single file of the archive, as listed in the `manifest.xml`.

    Attributes:
        location: location of the file in the archive, relative and starting
            with `./`, e.g., `./models/model.xml`
        format: format URI of the file, see `EntryFormat`
        master: marks the entry a tool should open first, e.g., the SED-ML file
            of a simulation study

    Example:
        ```python
        entry = ManifestEntry(
            location="./model.xml", format=EntryFormat.SBML_L3V2, master=True
        )
        ```
    """

    location: str
    format: str
    master: bool = False

    model_config = ConfigDict(use_enum_values=True, validate_assignment=True)

    @field_validator("location")
    @classmethod
    def _validate_location(cls, location: str) -> str:
        """Normalize the location, see `normalize_location`."""
        return normalize_location(location)

    @staticmethod
    def is_format(format_key: str, format: str) -> bool:
        """Check if a format URI matches a format key.

        Args:
            format_key: `sbml`, `sedml` or `sbgn`, which match all level and
                version variants, or the name of an `EntryFormat`
            format: format URI to check

        Returns:
            True if the format matches the key.
        """
        family = _FORMAT_FAMILIES.get(format_key.lower())
        if family:
            return family.search(format) is not None

        entry_format = EntryFormat.__members__.get(format_key.upper())
        return entry_format is not None and entry_format.value == format

    def is_sbml(self) -> bool:
        """Check if entry is SBML."""
        return ManifestEntry.is_format("sbml", self.format)

    def is_sedml(self) -> bool:
        """Check if entry is SED-ML."""
        return ManifestEntry.is_format("sedml", self.format)

    def is_sbgn(self) -> bool:
        """Check if entry is SBGN."""
        return ManifestEntry.is_format("sbgn", self.format)


class Manifest(BaseModel):
    """Content of the `manifest.xml`, i.e., the entries of an archive.

    The manifest behaves like a mapping keyed by location and always contains
    the two entries required by the specification: the archive itself (`.`) and
    the manifest (`./manifest.xml`).

    Attributes:
        entries: the manifest entries

    Example:
        ```python
        print(len(omex.manifest))
        print("./model.xml" in omex.manifest)
        entry = omex.manifest["./model.xml"]
        ```
    """

    _entries_dict: dict[str, ManifestEntry] = PrivateAttr()
    entries: list[ManifestEntry] = [
        ManifestEntry(location=".", format=EntryFormat.OMEX),
        ManifestEntry(
            location="./manifest.xml",
            format=EntryFormat.OMEX_MANIFEST,
        ),
    ]

    def __init__(self, **data: Any) -> None:
        """Initialize Manifest."""
        super().__init__(**data)
        self._entries_dict = {e.location: e for e in self.entries}

    def __contains__(self, location: str) -> bool:
        """Check if location is in manifest."""
        try:
            return normalize_location(location) in self._entries_dict
        except ValueError:
            return False

    def __getitem__(self, location: str) -> ManifestEntry:
        """Get entry by location."""
        return self._entries_dict[normalize_location(location)]

    def __len__(self) -> int:
        """Get number of entries."""
        return len(self.entries)

    @classmethod
    def from_manifest(cls, manifest_path: Path) -> "Manifest":
        """Read a manifest from a `manifest.xml` file.

        Args:
            manifest_path: path of the `manifest.xml`

        Returns:
            Manifest with the entries listed in the file.
        """
        tree = ET.parse(manifest_path)
        # `{*}` matches the manifest namespace and a missing namespace
        entries = [
            dict(content.attrib) for content in tree.getroot().findall("{*}content")
        ]
        return Manifest(entries=entries)

    def to_manifest_xml(self) -> str:
        """Serialize the manifest to `manifest.xml` content.

        Returns:
            The XML of the manifest as a string.
        """

        def content_line(e: ManifestEntry) -> str:
            master = "true" if e.master else "false"
            return (
                f"  <content location={quoteattr(e.location)} "
                f'format={quoteattr(e.format)} master="{master}" />'
            )

        lines = (
            [
                '<?xml version="1.0" encoding="UTF-8"?>',
                '<omexManifest xmlns="http://identifiers.org/combine.specifications/omex-manifest">',
            ]
            + [content_line(e) for e in self.entries]
            + ["</omexManifest>"]
        )
        return "\n".join(lines)

    def to_manifest(self, manifest_path: Path) -> None:
        """Write the manifest to a `manifest.xml` file.

        Args:
            manifest_path: path of the file to write
        """
        with open(manifest_path, "w", encoding="utf-8") as f_manifest:
            xml = self.to_manifest_xml()
            f_manifest.write(xml)

    def add_entry(self, entry: ManifestEntry) -> None:
        """Add an entry to the manifest.

        Duplicated locations are not checked, use `Omex.add_entry` to add
        a file together with its entry.

        Args:
            entry: entry to add
        """
        self.entries.append(entry)
        self._entries_dict[entry.location] = entry

    def remove_entry_for_location(self, location: str) -> ManifestEntry | None:
        """Remove entry for given location."""
        location = normalize_location(location)

        if location in DERIVED_LOCATIONS:
            logger.error(
                "Core location cannot be removed from manifest: '%s'.", location
            )
            return None
        if location not in self:
            logger.error("The location '%s' does not exist in manifest.", location)
            return None
        entry = self._entries_dict.pop(location)
        self.entries = [e for e in self.entries if e.location != location]
        return entry


class Omex:
    """COMBINE archive (OMEX), version 1.

    The content of the archive is kept in a temporary directory, `manifest`
    holds the corresponding entries. An archive read with `Omex.from_omex` or
    `Omex.from_url` is read lazily: its `manifest` is complete at once, while
    the file of an entry appears in the temporary directory when a caller asks
    for it, see `Omex.get_path`. Writing it back with `Omex.to_omex` copies
    every entry which was neither replaced nor asked for as the compressed
    blob it is, so reading an archive and changing one entry does not inflate
    and deflate the rest.

    Use the `from_*` constructors to read an archive and the `to_*` methods to
    write one:

    | read | write |
    | --- | --- |
    | `Omex.from_omex` from an omex file | `Omex.to_omex` to an omex file |
    | `Omex.from_url` from a url | `Omex.to_directory` to a directory |
    | `Omex.from_directory` from a directory | |

    An empty archive is filled with `Omex.add_entry`.

    One `Omex` can be used from several threads: the calls which reach the
    archive it was read from, i.e., `Omex.get_path`, `Omex.to_omex` and
    `Omex.to_directory`, are serialized with a lock of the instance, because
    the core gives access to one archive to one thread at a time. They are
    serialized, not parallel, so threads do not make reading an archive faster;
    they only keep working. Changing the `manifest` of one `Omex` from several
    threads at the same time is not supported.

    Attributes:
        manifest: entries of the archive, i.e., the content of the `manifest.xml`

    The temporary directory is removed by `Omex.close`, when the archive is
    used as a context manager and the block is left, or at the latest when the
    archive is garbage collected.

    Example:
        Using the archive as a context manager removes the temporary
        directory when the block is left:

        ```python
        with Omex.from_omex(Path("archive.omex")) as omex:
            print(omex)
        ```
    """

    def __init__(self) -> None:
        """Create an empty COMBINE archive."""
        self.manifest: Manifest = Manifest()
        self._tmp_dir: Path = Path(tempfile.mkdtemp(prefix="pymetadata_omex_"))
        self._finalizer = weakref.finalize(
            self, shutil.rmtree, self._tmp_dir, ignore_errors=True
        )
        #: the archive this one was read from, None for an archive built by hand
        self._archive: Archive | None = None
        #: locations whose file was extracted from `_archive`
        self._materialized: set[str] = set()
        #: file in the temporary directory of every location whose content was
        #: added or replaced by hand, i.e., the copy the archive owns
        self._changed: dict[str, Path] = {}
        #: serializes the calls which reach `_archive`, which the core hands to
        #: one thread at a time. Reentrant: those calls call each other.
        self._lock = threading.RLock()

    def close(self) -> None:
        """Remove the temporary directory with the archive content.

        The content which was read from a file is released as well, so that
        nothing is extracted into the removed directory afterwards. The archive
        cannot be used afterwards. Calling `close` more than once has no effect.
        """
        self._finalizer()
        self._archive = None

    def __enter__(self) -> "Omex":
        """Enter the context manager."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Remove the temporary directory with the archive content."""
        self.close()

    def __str__(self) -> str:
        """Get contents of archive string."""
        return pprint.pformat(self.manifest.entries, indent=4, compact=True)

    def get_path(self, location: str) -> Path:
        """Get the path of an entry in the extracted archive.

        The file of an entry of a read archive is extracted into the temporary
        directory here, i.e., when it is asked for the first time. Several
        threads can ask one `Omex` for a path: the extractions are serialized
        with a lock of the instance.

        Args:
            location: location of the entry, e.g., `./model.xml`

        Returns:
            Path of the file in the temporary directory of the archive, which
            can be passed on to a reader such as libsbml.

        Raises:
            KeyError: if no entry exists for the location
            ValueError: if the content of the entry cannot be read, e.g., for a
                member compressed with a method which is not supported
            ConcurrentUseError: if the same archive is used by another thread
                outside of this `Omex`
        """
        # check that entry exists (raises KeyError)
        entry = self.manifest[location]
        return self._materialize(entry.location)

    def _materialize(self, location: str) -> Path:
        """Get the path of an entry, extracting it from the read archive if needed.

        The path is returned as it is for an archive which was not read from a
        file, for a location whose content was added or replaced by hand, for
        the derived locations, which have no file, and for an entry the read
        archive has no content for; a caller which reads such a path sees the
        error of the file system, as it did before the content was read lazily.

        The lock of the instance is held while the archive is read, so two
        threads which ask for a path extract one member after the other instead
        of one of them being refused by the core.

        Args:
            location: normalized location of an entry, e.g., `./model.xml`

        Returns:
            Path of the file in the temporary directory of the archive.

        Raises:
            ValueError: if the content of the entry cannot be read
        """
        with self._lock:
            path = self._tmp_dir / location
            archive = self._archive
            if (
                archive is None
                or location in DERIVED_LOCATIONS
                or location in self._materialized
                or location in self._changed
            ):
                return path

            try:
                materialize(archive, location, path)
            except KeyError:
                logger.debug("No content in the archive for location: '%s'", location)
                return path
            self._materialized.add(location)
            return path

    def _touched(self, location: str) -> bool:
        """Check if the content of a location was added, replaced or extracted.

        Args:
            location: normalized location of an entry, e.g., `./model.xml`

        Returns:
            True if the file in the temporary directory is the content of the
            entry, i.e., the entry was added with `Omex.add_entry` or extracted
            by `Omex.get_path`. The content of such an entry is the file a
            caller has, also when that file is gone: the archive this one was
            read from must not answer for it any more.
        """
        return location in self._changed or location in self._materialized

    def _source_file(self, location: str) -> Path:
        """Get the file the content of an entry is written from.

        Args:
            location: normalized location of an entry, e.g., `./model.xml`

        Returns:
            The file in the temporary directory which holds the content of the
            entry. It does not have to exist: the content of an entry which was
            not changed is in the archive this one was read from.
        """
        return self._changed.get(location, self._tmp_dir / location)

    def _has_content(self, location: str) -> bool:
        """Check if the archive this one was read from holds the content of an entry.

        Args:
            location: normalized location of an entry, e.g., `./model.xml`

        Returns:
            True if the content can be written without a file. Nothing is
            inflated to answer this.
        """
        return self._archive is not None and has_bytes(self._archive, location)

    def _write_sources(self) -> dict[str, Path]:
        """Get the file of every entry which is written from a file.

        An entry whose content was added or replaced by hand, and an entry whose
        file was extracted into the temporary directory, where a caller may have
        changed it, are written from that file. The content of every other entry
        is copied from the archive this one was read from, as the compressed
        blob it already is. An entry with neither a file nor content in the
        archive is listed with its missing file, so that a write fails with the
        `FileNotFoundError` of that file, as it did before the swap.

        An entry a caller touched is written from its file also when that file
        is gone, which fails with the same `FileNotFoundError` instead of
        writing the content of the archive this one was read from: a caller who
        removed the file of an entry must not get the content it replaced.

        Returns:
            The file per location, for the locations which are written from one.
        """
        sources: dict[str, Path] = {}
        for entry in self.manifest.entries:
            location = entry.location
            if location in DERIVED_LOCATIONS:
                continue
            path = self._source_file(location)
            if (
                self._touched(location)
                or path.is_file()
                or not self._has_content(location)
            ):
                sources[location] = path
        return sources

    def _extract(self, location: str, destination: Path) -> None:
        """Write the content of one entry to a file outside of the archive.

        The bytes of an entry which was not extracted before are written to the
        destination, not into the temporary directory and from there to the
        destination, so that every entry is written once. An entry a caller
        touched is copied from its file, also when that file is gone, which
        fails instead of writing the content of the archive this one was read
        from.

        Args:
            location: normalized location of an entry, e.g., `./model.xml`
            destination: file to write, its parents are created

        Raises:
            FileNotFoundError: if the entry has no content, which holds for an
                entry a caller appended to the manifest without adding a file
                and for an entry whose file a caller removed. It names the
                missing file and sets `filename`, on every platform.
            ValueError: if the content of the entry cannot be read
        """
        with self._lock:
            source = self._source_file(location)
            archive = self._archive
            if (
                not self._touched(location)
                and not source.is_file()
                and archive is not None
            ):
                try:
                    materialize(archive, location, destination)
                except KeyError:
                    logger.debug(
                        "No content in the archive for location: '%s'", location
                    )
                else:
                    return

            if not source.exists():
                # the missing file is raised about here, not by `shutil.copy2`:
                # on windows `copy2` copies through the `CopyFile2` API, whose
                # error names no file at all ("[WinError 2] The system cannot
                # find the file specified"), and the file of which entry went
                # missing is the whole information a caller needs
                raise FileNotFoundError(
                    errno.ENOENT, os.strerror(errno.ENOENT), str(source)
                )

            destination.parent.mkdir(parents=True, exist_ok=True)
            logger.debug("'%s' -> '%s'", source, destination)
            shutil.copy2(src=str(source), dst=str(destination))

    @staticmethod
    def _check_omex_path(omex_path: Path) -> Path:
        """Check if omex path exist, is a file and a COMBINE archive."""
        if isinstance(omex_path, str):
            logger.warning("'omex_path' should be 'Path': '%s'", omex_path)
            omex_path = Path(omex_path)

        if not omex_path.exists():
            raise ValueError(f"'omex_path' does not exist: '{omex_path}'.")
        if not omex_path.is_file():
            raise ValueError(f"'omex_path' is not a file: '{omex_path}'.")

        return omex_path

    @staticmethod
    def _open_archive(omex_path: Path, password: bytes | None) -> "Archive":
        """Open the archive of a path, without extracting any of its entries.

        Args:
            omex_path: path of the omex file
            password: password of an encrypted archive

        Returns:
            The opened archive.

        Raises:
            ValueError: if the path does not exist, is not a file or is not a
                COMBINE archive, i.e., a zip archive with a `manifest.xml`, or
                if the password is wrong or missing
        """
        omex_path = Omex._check_omex_path(omex_path)
        try:
            return open_archive(omex_path.read_bytes(), password)
        except ValueError as error:
            # the bridge reports the content, the caller gave a path. The type
            # is kept, so a caller still tells a `PasswordError` from the rest.
            raise type(error)(f"{error}: '{omex_path}'.") from error

    @staticmethod
    def is_omex(omex_path: Path) -> bool:
        """Check if the path is a COMBINE archive.

        The file must be a zip archive containing a `manifest.xml`. This is a
        question about the structure of the file: it is answered from the
        central directory of the zip, so it does not depend on the size of the
        file and does not read any member. An encrypted archive is a COMBINE
        archive as well, its manifest is only not readable without the password.

        The names of the central directory are normalized before they are
        compared, as `Omex.from_omex` normalizes them, so a container whose
        manifest is stored as `./manifest.xml`, or with a backslash as the
        separator, is an archive for both. A name which cannot be normalized,
        because it is absolute or points outside of the archive, is no
        `manifest.xml`; such a container is still structurally an archive if
        another member is one, although `Omex.from_omex` refuses it.

        Args:
            omex_path: path to check

        Returns:
            True if the path is a COMBINE archive.

        Raises:
            ValueError: if the path does not exist or is not a file
            OSError: if the file exists and cannot be read
        """
        omex_path = Omex._check_omex_path(omex_path)

        if declares_manifest(omex_path):
            return True

        logger.warning(
            "No 'manifest.xml' in '%s', it is no COMBINE archive.", omex_path
        )
        return False

    @staticmethod
    def from_omex(omex_path: Path, password: bytes | None = None) -> "Omex":
        """Read a COMBINE archive from a path.

        The entries are taken from the `manifest.xml` of the archive, followed
        by the members the manifest does not list, sorted by their location; an
        entry of the manifest which no member provides is dropped. The content
        of an entry is extracted into the temporary directory of the archive
        when it is asked for, see `Omex.get_path`.

        Args:
            omex_path: path of the omex file
            password: password of an encrypted archive

        Returns:
            Omex with the content of the archive.

        Raises:
            ValueError: if the path does not exist, is not a file or is not a
                COMBINE archive, i.e., a zip archive with a `manifest.xml`, or
                if the password is wrong or missing

        Example:
            ```python
            omex = Omex.from_omex(Path("archive.omex"))
            ```
        """
        archive = Omex._open_archive(omex_path, password)

        omex = Omex()
        try:
            # the lock is held although the archive is not shared yet: every
            # call which reaches the core goes through it, without an exception
            with omex._lock:
                omex._archive = archive
                for location, _, _, method in archive.members:
                    if method not in _ALLOWED_METHODS:
                        logger.warning(
                            "Compression of '%s' is not deflate, as required by "
                            "the specification: '%s'",
                            location,
                            method,
                        )

                for entry in entries_for_archive(archive, _format_from_suffix_and_head):
                    omex.manifest.add_entry(
                        ManifestEntry(
                            location=str(entry["location"]),
                            format=str(entry["format"]),
                            master=bool(entry["master"]),
                        )
                    )
        except BaseException:
            omex.close()
            raise

        return omex

    @staticmethod
    def from_url(omex_url: str, password: bytes | None = None) -> "Omex":
        """Read a COMBINE archive from a url.

        The archive is downloaded to a temporary file and read from there.

        Args:
            omex_url: url of the omex file
            password: password of an encrypted archive

        Returns:
            Omex with the content of the archive.

        Raises:
            ValueError: if the url is not an http or https url
            requests.RequestException: if the archive could not be downloaded

        Example:
            ```python
            omex = Omex.from_url(
                "https://github.com/matthiaskoenig/canagliflozin-model/"
                "releases/download/0.7.0/canagliflozin_model.omex"
            )
            ```
        """
        scheme = urlparse(omex_url).scheme.lower()
        if scheme not in {"http", "https"}:
            raise ValueError(
                f"Only http and https urls are supported, but url scheme is "
                f"'{scheme}': '{omex_url}'."
            )

        fd, tmp_name = tempfile.mkstemp(suffix=".omex")
        tmp_path = Path(tmp_name)
        try:
            # streamed, so a large archive is not held in memory
            with (
                os.fdopen(fd, "wb") as tmp,
                get_session().get(omex_url, stream=True) as response,
            ):
                response.raise_for_status()
                for chunk in response.iter_content(chunk_size=1 << 16):
                    tmp.write(chunk)
            return Omex.from_omex(tmp_path, password=password)
        finally:
            tmp_path.unlink(missing_ok=True)

    @classmethod
    def from_directory(cls, directory: Path) -> "Omex":
        """Create a COMBINE archive from a directory.

        If the directory contains a `manifest.xml`, the entries listed there are
        reused. The format of every other file is inferred with
        `Omex.guess_format`; SED-ML files added this way get `master=True`,
        as they are the entry point of a simulation study.

        The entries are in the order of the manifest, followed by the files
        which the manifest does not list, sorted by their location. The order
        does not depend on the file system.

        Args:
            directory: directory with the content of the archive

        Returns:
            Omex with one entry per file in the directory.

        Raises:
            ValueError: if the directory does not exist or is not a directory

        Example:
            ```python
            omex = Omex.from_directory(Path("./study"))
            omex.to_omex(Path("study.omex"))
            ```
        """
        directory = Omex._check_directory(directory)
        omex = Omex()
        try:
            for file_path, entry in Omex._entries_for_directory(directory):
                omex.add_entry(entry_path=file_path, entry=entry)
        except BaseException:
            omex.close()
            raise

        return omex

    @staticmethod
    def _check_directory(directory: Path) -> Path:
        """Check that the directory exists and is a directory."""
        if isinstance(directory, str):
            logger.warning("'directory' should be 'Path': '%s'", directory)
            directory = Path(directory)

        if not directory.exists():
            raise ValueError(f"'directory' does not exist: '{directory}'.")
        if not directory.is_dir():
            raise ValueError(f"'directory' is not a directory: '{directory}'.")

        return directory

    @staticmethod
    def _entries_for_directory(directory: Path) -> list[tuple[Path, ManifestEntry]]:
        """Get the manifest entries for the files of a directory.

        See `Omex.from_directory` for the entries and their order.

        Args:
            directory: directory with the content of an archive

        Returns:
            Path of every file except the `manifest.xml` together with its entry.
        """
        manifest_path: Path = directory / "manifest.xml"
        manifest: Manifest | None = None
        if manifest_path.exists():
            manifest = Manifest.from_manifest(manifest_path)
        else:
            logger.warning(
                "No 'manifest.xml' in directory, the entries are created from the "
                "files: '%s'.",
                directory,
            )

        # locations of all files
        file_paths: dict[str, Path] = {}
        for file_path in directory.rglob("*"):
            if not file_path.is_file():
                continue
            location = normalize_location(file_path.relative_to(directory).as_posix())
            if location == "./manifest.xml":
                # manifest is created from the internal manifest entries
                continue
            file_paths[location] = file_path

        # The order of the file system differs between machines: the entries are
        # in the order of the manifest, followed by the files which the manifest
        # does not list, by location.
        positions: dict[str, int] = {}
        if manifest:
            positions = {e.location: k for k, e in enumerate(manifest.entries)}
        locations = sorted(
            file_paths, key=lambda loc: (positions.get(loc, len(positions)), loc)
        )

        entries: list[tuple[Path, ManifestEntry]] = []
        for location in locations:
            file_path = file_paths[location]
            logger.debug("'%s' -> '%s'", file_path, location)
            entry: ManifestEntry
            if manifest and location in manifest:
                # use entry from existing manifest
                entry = manifest[location]
            else:
                if manifest:
                    logger.warning(
                        "Entry with location missing in manifest.xml: '%s'",
                        location,
                    )
                format = Omex.guess_format(file_path)
                entry = ManifestEntry(
                    location=location,
                    format=format,
                    # SED-ML files are the entry point of a simulation study
                    master=ManifestEntry.is_format(format_key="sedml", format=format),
                )
            entries.append((file_path, entry))

        return entries

    def add_entry(self, entry_path: Path, entry: ManifestEntry) -> None:
        """Add a file to the archive.

        The file is copied into the archive, i.e., later changes to the source
        file do not affect the content of the archive. Adding a second entry for
        an existing location replaces the first one and logs a warning.

        Args:
            entry_path: path of the file to add
            entry: manifest entry describing location, format and master flag

        Raises:
            ValueError: if `entry_path` does not exist or is not a file

        Example:
            ```python
            omex.add_entry(
                entry_path=Path("model.xml"),
                entry=ManifestEntry(
                    location="./model.xml",
                    format=EntryFormat.SBML_L3V2,
                    master=True,
                ),
            )
            ```
        """
        if isinstance(entry_path, str):
            logger.warning("'entry_path' should be 'Path': '%s'", entry_path)
            entry_path = Path(entry_path)

        if not entry_path.exists():
            raise ValueError(f"'entry_path' does not exist: '{entry_path}'.")
        if not entry_path.is_file():
            raise ValueError(f"'entry_path' is not a file: '{entry_path}'.")

        # the archive keeps its own entry, changes of the caller do not affect it
        entry = entry.model_copy()
        if entry.location in self.manifest:
            logger.warning(
                "Location already exists and is overwritten: '%s'.", entry.location
            )
            self.manifest.remove_entry_for_location(entry.location)

        # copy path
        destination = self._tmp_dir / entry.location
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src=entry_path, dst=destination)

        # the copy is the content of the entry, not what a read archive holds
        # and not the file of the caller, which may change or be removed
        self._changed[entry.location] = destination
        self._materialized.discard(entry.location)

        # add entry
        self.manifest.add_entry(entry)

    def remove_entry_for_location(self, location: str) -> ManifestEntry | None:
        """Remove an entry and the corresponding file from the archive.

        Args:
            location: location of the entry, e.g., `./model.xml`

        Returns:
            The removed entry, or None if no entry exists for the location.
        """
        entry = self.manifest.remove_entry_for_location(location)
        if entry:
            (self._tmp_dir / entry.location).unlink(missing_ok=True)
            self._changed.pop(entry.location, None)
            self._materialized.discard(entry.location)
        return entry

    def to_omex(
        self,
        omex_path: Path,
        password: str | None = None,
        compression: int = zipfile.ZIP_DEFLATED,
        compresslevel: int = 9,
    ) -> None:
        """Write the archive to an omex file.

        The `manifest.xml` is generated from the entries of the archive. By
        definition OMEX files are zip deflated. The archive is written to a
        temporary file first, so a failing write does not leave a broken file
        or destroy an existing one.

        An entry of an archive which was read from a file and whose content was
        neither replaced nor extracted is copied as the compressed blob it is:
        it is neither inflated nor deflated again and keeps the compression of
        the archive it came from, which is what makes writing an archive back
        cheap. A `compresslevel` other than the default and a `compression`
        other than `ZIP_DEFLATED` deflate every entry again instead.

        A write applies the removals of the manifest to the archive this one was
        read from, so writing is not free of side effects: an entry which was
        removed from `manifest` loses its content here when the archive is
        written. Declaring that location again afterwards and writing a second
        time fails with `FileNotFoundError`, because neither a file in the
        temporary directory nor content in the archive is left for it. A write
        which repeats the same entries writes the same bytes again, and
        removing an entry with `Omex.remove_entry_for_location` before the first
        write is unaffected.

        Args:
            omex_path: path of the omex file to write
            password: unused, encrypted archives cannot be written yet
            compression: zipfile compression algorithm. A COMBINE archive is
                deflated by definition and nothing else is written: a request
                for another algorithm is logged and the entries are deflated,
                `ZIP_STORED` at level 0.
            compresslevel: level of compression, 0-9 (see zlib). Larger values
                compress better. Only a level other than the default deflates
                the entries again. `-1` is accepted as the default level, for
                compatibility with `zipfile`.

        Raises:
            FileNotFoundError: if an entry of the manifest has no content, i.e.,
                neither a file in the temporary directory nor content in the
                archive this one was read from, which includes an entry whose
                file a caller added or extracted and then removed
            ValueError: if the content of an entry cannot be read, the core
                refuses an entry or `compresslevel` is an integer outside of
                0 to 9 (`-1` is the default)
            TypeError: if `compresslevel` is not an integer
            ConcurrentUseError: if the same archive is used by another thread
                outside of this `Omex`

        Example:
            ```python
            omex.to_omex(Path("archive.omex"))
            ```
        """
        if isinstance(omex_path, str):
            logger.warning("'omex_path' should be 'Path': '%s'", omex_path)
            omex_path = Path(omex_path)

        # writing over an existing archive is what a factory which regenerates
        # its archive does at every run, so it is no warning; the archive is
        # replaced atomically below
        if omex_path.exists():
            logger.debug("Existing omex is overwritten: '%s'", omex_path)

        # -1 is the default of zlib and zipfile, the default of this library is 9
        level = 9 if compresslevel == -1 else compresslevel
        if compression != zipfile.ZIP_DEFLATED:
            # the core writes deflate alone; stored members are deflated at 0
            level = 0 if compression == zipfile.ZIP_STORED else level
            logger.warning(
                "A COMBINE archive is deflated, the compression '%s' is not "
                "written: the entries are deflated at level %s.",
                compression,
                level,
            )
        omex_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=omex_path.parent, prefix=f".{omex_path.name}."
        )
        tmp_path = Path(tmp_name)
        # the core opens the path itself, so the descriptor of the temporary file is
        # closed first: on windows a file which is open cannot be opened again
        os.close(fd)
        try:
            with self._lock:
                write_archive_to_path(
                    self._archive,
                    self.manifest.entries,
                    self._write_sources(),
                    tmp_path,
                    recompress=level != 9 or compression != zipfile.ZIP_DEFLATED,
                    level=level,
                )
            set_regular_file_mode(tmp_path)
            tmp_path.replace(omex_path)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

    def to_directory(self, output_dir: Path) -> None:
        """Extract the archive to a directory.

        The `manifest.xml` is written next to the files, so the result can be
        read back with `Omex.from_directory`. Every entry is written once: the
        content of an entry which was not extracted before goes from the
        archive to the directory, not through the temporary directory.

        Args:
            output_dir: directory to write to, created if it does not exist

        Raises:
            FileNotFoundError: if an entry of the manifest has no content, i.e.,
                neither a file in the temporary directory nor content in the
                archive this one was read from, which includes an entry whose
                file a caller added or extracted and then removed. It names the
                missing file and sets `filename`, on every platform.
            ValueError: if the content of an entry cannot be read
            ConcurrentUseError: if the same archive is used by another thread
                outside of this `Omex`

        Example:
            ```python
            omex.to_directory(Path("./unpacked"))
            ```
        """
        if isinstance(output_dir, str):
            logger.warning("'output_dir' should be 'Path': '%s'", output_dir)
            output_dir = Path(output_dir)

        if output_dir and not output_dir.exists():
            logger.warning("Creating working directory: %s", output_dir)
            output_dir.mkdir(parents=True, exist_ok=True)

        # iterate over all locations and write them to the destination. The lock
        # is held over all of them, so a write in another thread cannot change
        # the archive while it is extracted.
        with self._lock:
            for entry in self.manifest.entries:
                if entry.location in DERIVED_LOCATIONS:
                    continue
                self._extract(entry.location, output_dir / entry.location)

        # write manifest.xml
        self.manifest.to_manifest(manifest_path=output_dir / "manifest.xml")

    def entries_by_format(self, format_key: str) -> list[ManifestEntry]:
        """Get all entries of a given format.

        Args:
            format_key: `sbml`, `sedml` or `sbgn`, which match all level and
                version variants, or the name of an `EntryFormat`

        Returns:
            List of matching entries, empty if the archive contains none.

        Example:
            ```python
            for entry in omex.entries_by_format("sbml"):
                print(entry.location)
            ```
        """
        entries: list[ManifestEntry] = []
        for entry in self.manifest.entries:
            if ManifestEntry.is_format(format_key, entry.format):
                entries.append(entry)

        return entries

    @staticmethod
    def lookup_format(format_key: str) -> str:
        """Look up the format URI for a format key.

        Args:
            format_key: name of an `EntryFormat`, e.g., `sbml` or `csv`

        Returns:
            The format URI, or the URI for an unknown media type if the key
            cannot be resolved.
        """
        if hasattr(EntryFormat, format_key.upper()):
            return str(getattr(EntryFormat, format_key.upper()).value)

        logger.error("Unknown format_key: %s", format_key)
        return PURL_PREFIX + "application/x.unknown"

    @staticmethod
    def guess_format(path: Path) -> str:
        """Guess the format URI of a file.

        The start of `.xml` files is inspected to tell SBML, SED-ML, CellML and
        COPASI apart; for every other file the suffix decides.

        Args:
            path: path of the file

        Returns:
            The format URI, or the URI for an unknown media type if the format
            cannot be determined.
        """
        extension = path.suffix[1:].lower()
        head = b""
        if extension == "xml":
            # bytes, so the guess does not depend on the encoding of the file
            with open(path, "rb") as f_in:
                head = f_in.read(256)
        return _format_from_suffix_and_head(extension, head)
