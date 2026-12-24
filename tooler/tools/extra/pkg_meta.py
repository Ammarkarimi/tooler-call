"""Package metadata tools: open-source licenses, .gitignore templates and dependency manifests.

* License_Info_Tool explains licenses from a built-in table of ~55 common licenses (choosealicense.com-style
  permissions/conditions/limitations, copyleft strength, OSI approval, patent grant), parses SPDX expressions and
  checks a project license against dependency licenses. Ids outside the table are looked up in SPDX's license list
  (raw.githubusercontent.com/spdx/license-list-data, cached a day); without that host it works from the table.
  Nothing it says is legal advice.
* Gitignore_Template_Tool fetches templates from github/gitignore (raw.githubusercontent.com, cached a day),
  combines several, and checks which paths a .gitignore ignores with git's matching rules (offline).
* Manifest_Parser_Tool parses dependency files offline into one normalized list (TOML files need Python 3.11+).

No API keys are needed.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import xml.etree.ElementTree as ET
from collections import Counter
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

from ..base import BaseTool, time_left
from ._common import ToolError, clip, error_result, http_get

try:  # Python 3.11+
    import tomllib
except ImportError:  # pragma: no cover - Python 3.10
    tomllib = None  # type: ignore[assignment]


# --------------------------------------------------------------------------- #
# Input coercion
# --------------------------------------------------------------------------- #
def _as_list(value: Any, limit: int = 500, split: str = r"[\n,;]+") -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("["):
            try:
                return _as_list(json.loads(text), limit, split)
            except ValueError:
                pass
        items = re.split(split, text)
    elif isinstance(value, (list, tuple, set)):
        items = [str(v) for v in value if v is not None]
    else:
        items = [str(value)]
    return [i.strip() for i in items if i and i.strip()][:limit]


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None or value == "":
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "y", "on")


def _as_int(value: Any, default: int, lo: int, hi: int) -> int:
    try:
        number = int(float(str(value).strip())) if value not in (None, "") else default
    except (TypeError, ValueError):
        number = default
    return max(lo, min(number, hi))


# --------------------------------------------------------------------------- #
# Licenses
# --------------------------------------------------------------------------- #
DISCLAIMER = ("Not legal advice: an automated reading of common license terms and FSF/OSI guidance. Check the "
              "actual license texts, notices and exceptions, and ask a lawyer for decisions that matter.")
SPDX_URL = "https://raw.githubusercontent.com/spdx/license-list-data/main/json/licenses.json"
PERMISSIONS = {"commercial": "Commercial use", "modify": "Modification", "distribute": "Distribution",
               "private": "Private use", "patent": "Patent use (express patent grant)"}
CONDITIONS = {
    "notice": "Include the copyright and license notice",
    "notice-src": "Include the notice in source copies (not needed for binaries)",
    "changes": "State changes made to the files",
    "disclose": "Make the source available when distributing",
    "network": "Offer the source to users who interact with it over a network",
    "same": "License modified versions and combined works under the same license",
    "same-file": "Keep modified files/modules under the same license (other files may use any license)",
    "same-lib": "Keep changes to the library under the same license; programs linking to it may use any license",
    "advertising": "Credit the authors in advertising materials",
    "noncommercial": "Non-commercial use only",
    "noderivs": "Share only unmodified copies",
    "service": "Offering it as a service requires releasing the whole service stack's source under SSPL",
    "production": "Production use only as the Additional Use Grant allows, until the Change Date",
    "no-saas": "Do not offer it as a hosted/managed service or bypass license keys",
    "good-not-evil": "'Shall be used for Good, not Evil' (a use restriction that makes it non-free)",
    "fonts": "Fonts may be bundled with any software but not sold alone; modified fonts stay OFL",
}
LIMITATIONS = {"liability": "No liability", "warranty": "No warranty", "trademark": "No trademark rights",
               "no-patent": "Expressly grants no patent rights"}
OBLIGATIONS = {
    "notice": "keep its copyright and license notice in what you ship",
    "notice-src": "keep its notice in source copies",
    "changes": "mark the changes you make to its files",
    "advertising": "credit its authors in advertising materials",
    "disclose": "provide its source, including your changes to it",
    "same-file": "keep your changes to its files under its license and publish their source",
    "same-lib": "keep changes to the library under its license, provide its source and let users relink your "
                "program with a modified library (dynamic linking or object files)",
    "fonts": "keep the fonts under OFL and don't sell them by themselves",
}

_P4, _P5 = "commercial modify distribute private", "commercial modify distribute patent private"
_LW, _LTW = "liability warranty", "liability trademark warranty"
_CC_L = "liability trademark no-patent warranty"
_GPL2 = ("Strong copyleft: distributing the program or a work based on it (linked code too, per the FSF) requires "
         "the whole under the GPL with source.")
_LGPL = ("Library copyleft: changes to the library stay LGPL; programs may link to it under any license if users "
         "can relink with a modified library.")
# id, name, kind, copyleft, OSI, FSF libre, patent grant, permissions, conditions, limitations, summary
_ROWS: List[Tuple[Any, ...]] = [
    ("MIT", "MIT License", "permissive", "none", True, True, False, _P4, "notice", _LW,
     "Short permissive license: do almost anything, including closed-source use, if you keep the notice."),
    ("MIT-0", "MIT No Attribution", "public-domain", "none", True, None, False, _P4, "", _LW,
     "MIT without the notice requirement."),
    ("0BSD", "BSD Zero Clause License", "public-domain", "none", True, None, False, _P4, "", _LW,
     "ISC without the notice requirement."),
    ("ISC", "ISC License", "permissive", "none", True, True, False, _P4, "notice", _LW,
     "Equivalent to MIT/BSD-2-Clause in simpler words."),
    ("BSD-2-Clause", 'BSD 2-Clause "Simplified" License', "permissive", "none", True, True, False, _P4, "notice",
     _LW, "Permissive: keep the notice and disclaimer in source and binary copies."),
    ("BSD-3-Clause", 'BSD 3-Clause "New" or "Revised" License', "permissive", "none", True, True, False, _P4,
     "notice", _LW, "BSD-2-Clause plus: don't use the authors' names to endorse derived products."),
    ("BSD-3-Clause-Clear", "BSD 3-Clause Clear License", "permissive", "none", False, True, False, _P4, "notice",
     "liability no-patent warranty", "BSD-3-Clause that expressly grants no patent rights."),
    ("BSD-4-Clause", 'BSD 4-Clause "Original" or "Old" License', "permissive", "none", False, True, False, _P4,
     "notice advertising", _LW, "Original BSD with the advertising clause; incompatible with the GPL."),
    ("Apache-2.0", "Apache License 2.0", "permissive", "none", True, True, True, _P5, "notice changes", _LTW,
     "Permissive with an express patent grant (ends if you sue over patents); keep NOTICE files and mark changes. "
     "Compatible with GPL-3.0, not GPL-2.0-only."),
    ("ECL-2.0", "Educational Community License v2.0", "permissive", "none", True, True, True, _P5, "notice changes",
     _LTW, "Apache-2.0 variant with a narrower patent grant."),
    ("UPL-1.0", "Universal Permissive License v1.0", "permissive", "none", True, True, True, _P5, "notice", _LW,
     "MIT-style license with an express patent grant."),
    ("BlueOak-1.0.0", "Blue Oak Model License 1.0.0", "permissive", "none", True, None, True, _P5, "notice", _LW,
     "Plain-language permissive license with a patent grant."),
    ("AFL-3.0", "Academic Free License v3.0", "permissive", "none", True, True, True, _P5, "notice", _LTW,
     "Permissive with patent grant and termination; incompatible with the GPL."),
    ("BSL-1.0", "Boost Software License 1.0", "permissive", "none", True, True, False, _P4, "notice-src", _LW,
     "Permissive; the notice is needed only in source copies, not compiled binaries."),
    ("Zlib", "zlib License", "permissive", "none", True, True, False, _P4, "notice-src changes", _LW,
     "Permissive: don't misrepresent the origin, mark altered source versions."),
    ("PostgreSQL", "PostgreSQL License", "permissive", "none", True, None, False, _P4, "notice", _LW,
     "Short MIT/BSD-style license."),
    ("NCSA", "University of Illinois/NCSA Open Source License", "permissive", "none", True, True, False, _P4,
     "notice", _LW, "BSD/MIT-style license (old LLVM license)."),
    ("Unicode-3.0", "Unicode License v3", "permissive", "none", True, None, False, _P4, "notice", _LW,
     "Permissive license for Unicode data files and software."),
    ("Python-2.0", "Python License 2.0", "permissive", "none", True, True, False, _P4, "notice changes", _LTW,
     "CPython's PSF license stack: permissive and GPL-compatible."),
    ("PSF-2.0", "Python Software Foundation License 2.0", "permissive", "none", False, None, False, _P4,
     "notice changes", _LTW, "The PSF license: permissive and GPL-compatible."),
    ("Unlicense", "The Unlicense", "public-domain", "none", True, True, False, _P4, "", _LW,
     "Public-domain dedication with a permissive fallback."),
    ("CC0-1.0", "Creative Commons Zero v1.0 Universal", "public-domain", "none", False, True, False, _P4, "", _CC_L,
     "Public-domain dedication; keeps patent rights, so OSI has not approved it for software."),
    ("WTFPL", "Do What The F*ck You Want To Public License", "public-domain", "none", False, True, False, _P4, "", "",
     "Public-domain-like with no warranty disclaimer; legally vague."),
    ("MPL-2.0", "Mozilla Public License 2.0", "weak-copyleft", "weak", True, True, True, _P5,
     "disclose notice same-file", _LTW, "File-level copyleft: changes to MPL files stay MPL with source available; "
     "combine freely with other code. GPL-compatible unless marked 'Incompatible With Secondary Licenses'."),
    ("MPL-1.1", "Mozilla Public License 1.1", "weak-copyleft", "weak", True, True, True, _P5,
     "disclose notice same-file", _LTW, "Older MPL; incompatible with the GPL."),
    ("LGPL-2.0-only", "GNU Library General Public License v2 only", "weak-copyleft", "weak", True, True, False, _P4,
     "disclose notice same-lib changes", _LW, _LGPL),
    ("LGPL-2.0-or-later", "GNU Library General Public License v2 or later", "weak-copyleft", "weak", True, True,
     False, _P4, "disclose notice same-lib changes", _LW, _LGPL),
    ("LGPL-2.1-only", "GNU Lesser General Public License v2.1 only", "weak-copyleft", "weak", True, True, False, _P4,
     "disclose notice same-lib changes", _LW, _LGPL),
    ("LGPL-2.1-or-later", "GNU Lesser General Public License v2.1 or later", "weak-copyleft", "weak", True, True,
     False, _P4, "disclose notice same-lib changes", _LW, _LGPL),
    ("LGPL-3.0-only", "GNU Lesser General Public License v3.0 only", "weak-copyleft", "weak", True, True, True, _P5,
     "disclose notice same-lib changes", _LW, _LGPL + " Adds GPL-3.0's patent grant."),
    ("LGPL-3.0-or-later", "GNU Lesser General Public License v3.0 or later", "weak-copyleft", "weak", True, True,
     True, _P5, "disclose notice same-lib changes", _LW, _LGPL + " Adds GPL-3.0's patent grant."),
    ("GPL-2.0-only", "GNU General Public License v2.0 only", "strong-copyleft", "strong", True, True, False, _P4,
     "disclose notice same changes", _LW, _GPL2 + " Incompatible with Apache-2.0 and GPL-3.0."),
    ("GPL-2.0-or-later", "GNU General Public License v2.0 or later", "strong-copyleft", "strong", True, True, False,
     _P4, "disclose notice same changes", _LW, _GPL2 + " Recipients may use GPL-3.0 instead."),
    ("GPL-3.0-only", "GNU General Public License v3.0 only", "strong-copyleft", "strong", True, True, True, _P5,
     "disclose notice same changes", _LW, _GPL2 + " Adds a patent grant and anti-tivoization terms; compatible "
     "with Apache-2.0 and combinable with AGPL-3.0."),
    ("GPL-3.0-or-later", "GNU General Public License v3.0 or later", "strong-copyleft", "strong", True, True, True,
     _P5, "disclose notice same changes", _LW, _GPL2 + " Adds a patent grant and anti-tivoization terms."),
    ("AGPL-3.0-only", "GNU Affero General Public License v3.0 only", "network-copyleft", "network", True, True, True,
     _P5, "disclose notice network same changes", _LW,
     "GPL-3.0 plus a network clause: users of a modified version over a network must be offered its source."),
    ("AGPL-3.0-or-later", "GNU Affero General Public License v3.0 or later", "network-copyleft", "network", True,
     True, True, _P5, "disclose notice network same changes", _LW,
     "GPL-3.0 plus a network clause: users of a modified version over a network must be offered its source."),
    ("EPL-1.0", "Eclipse Public License 1.0", "weak-copyleft", "weak", True, True, True, _P5,
     "disclose notice same-file", _LW, "Module-level copyleft; incompatible with the GPL."),
    ("EPL-2.0", "Eclipse Public License 2.0", "weak-copyleft", "weak", True, True, True, _P5,
     "disclose notice same-file", _LW,
     "Module-level copyleft; GPL-compatible only if the code names GPL-2.0+ as a Secondary License."),
    ("CDDL-1.0", "Common Development and Distribution License 1.0", "weak-copyleft", "weak", True, True, True, _P5,
     "disclose notice same-file", _LTW, "File-level copyleft (MPL-1.1 based); incompatible with the GPL."),
    ("CDDL-1.1", "Common Development and Distribution License 1.1", "weak-copyleft", "weak", True, None, True, _P5,
     "disclose notice same-file", _LTW, "File-level copyleft; incompatible with the GPL."),
    ("MS-PL", "Microsoft Public License", "weak-copyleft", "weak", True, True, True, _P5, "notice",
     "trademark warranty", "Permissive-style with a patent grant; source copies stay MS-PL. Not GPL-compatible."),
    ("MS-RL", "Microsoft Reciprocal License", "weak-copyleft", "weak", True, True, True, _P5,
     "disclose notice same-file", "trademark warranty", "File-level copyleft; incompatible with the GPL."),
    ("Artistic-2.0", "Artistic License 2.0", "weak-copyleft", "weak", True, True, True, _P5, "notice changes", _LTW,
     "Perl's license: modified versions must be made freely available or renamed. GPL-compatible."),
    ("OFL-1.1", "SIL Open Font License 1.1", "weak-copyleft", "weak", True, True, False, _P4, "notice fonts", _LW,
     "Font license: bundle and embed freely; modified fonts stay OFL."),
    ("EUPL-1.2", "European Union Public License 1.2", "network-copyleft", "network", True, True, True, _P5,
     "disclose notice network same changes", _LTW, "Copyleft that also covers network use; its compatibility "
     "clause allows distributing combined works under GPL, AGPL, LGPL, MPL-2.0, EPL, OSL and others."),
    ("OSL-3.0", "Open Software License 3.0", "network-copyleft", "network", True, True, True, _P5,
     "disclose notice network same changes", _LTW, "Copyleft covering 'external deployment'; not GPL-compatible."),
    ("CC-BY-4.0", "Creative Commons Attribution 4.0 International", "permissive", "none", False, True, False, _P4,
     "notice changes", _CC_L, "Attribution license for content (docs, images, data); not meant for software."),
    ("CC-BY-SA-4.0", "Creative Commons Attribution Share Alike 4.0 International", "strong-copyleft", "strong",
     False, True, False, _P4, "notice changes same", _CC_L,
     "Share-alike content license (one-way compatible with GPL-3.0); not meant for software."),
    ("CC-BY-NC-4.0", "Creative Commons Attribution Non Commercial 4.0 International", "non-commercial", "none",
     False, False, False, "modify distribute private", "notice changes noncommercial", _CC_L,
     "Forbids commercial use; not an open-source license."),
    ("CC-BY-NC-SA-4.0", "Creative Commons Attribution Non Commercial Share Alike 4.0 International",
     "non-commercial", "strong", False, False, False, "modify distribute private",
     "notice changes same noncommercial", _CC_L, "Non-commercial share-alike; not an open-source license."),
    ("CC-BY-ND-4.0", "Creative Commons Attribution No Derivatives 4.0 International", "restricted", "none", False,
     False, False, "commercial distribute private", "notice noderivs", _CC_L,
     "No adaptations may be shared; not an open-source license."),
    ("SSPL-1.0", "Server Side Public License, v 1", "source-available", "network", False, None, True, _P5,
     "disclose notice network same changes service", _LW,
     "MongoDB's AGPL-derived license: offering it as a service requires releasing the whole service stack's "
     "source. Not OSI-approved."),
    ("BUSL-1.1", "Business Source License 1.1", "source-available", "none", False, None, False,
     "modify distribute private", "notice production", _LW,
     "Source-available: production use only per the Additional Use Grant; each version becomes open source "
     "(the Change License) after the Change Date."),
    ("Elastic-2.0", "Elastic License 2.0", "source-available", "none", False, None, False, _P4, "notice no-saas",
     _LW, "Source-available: no hosted/managed-service offering, no bypassing license keys. Not open source."),
    ("JSON", "JSON License", "restricted", "none", False, False, False, _P4, "notice good-not-evil", _LW,
     "MIT plus 'used for Good, not Evil': not free software and GPL-incompatible."),
    ("LicenseRef-Proprietary", "Proprietary / all rights reserved", "proprietary", "none", False, False, False,
     "", "", "", "No open-source license: use needs the owner's permission. npm's UNLICENSED means this."),
]
LICENSES: Dict[str, Dict[str, Any]] = {}
for _r in _ROWS:
    LICENSES[_r[0]] = {"id": _r[0], "name": _r[1], "kind": _r[2], "copyleft": _r[3], "osi_approved": _r[4],
                       "fsf_libre": _r[5], "patent_grant": _r[6], "permissions": _r[7].split(),
                       "conditions": _r[8].split(), "limitations": _r[9].split(), "summary": _r[10]}
_LOWER_IDS = {lid.lower(): lid for lid in LICENSES}
_COPYLEFT_RANK = {"none": 0, "weak": 1, "strong": 2, "network": 3}
_ONLY_TO_LATER = {f"{f}-{v}-only": f"{f}-{v}-or-later" for f, v in
                  (("GPL", "2.0"), ("GPL", "3.0"), ("LGPL", "2.0"), ("LGPL", "2.1"), ("LGPL", "3.0"), ("AGPL", "3.0"))}
EXCEPTIONS = {  # lower id -> (id, relaxes copyleft for users of the code?, what it allows)
    "classpath-exception-2.0": ("Classpath-exception-2.0", True, "independent modules linked to it may use any license."),
    "llvm-exception": ("LLVM-exception", True, "removes Apache-2.0's GPL-2.0 incompatibility and binary attribution."),
    "gcc-exception-3.1": ("GCC-exception-3.1", True, "programs compiled with GCC's runtime libraries may use any license."),
    "gcc-exception-2.0": ("GCC-exception-2.0", True, "linking the runtime library into programs imposes no GPL terms."),
    "autoconf-exception-3.0": ("Autoconf-exception-3.0", True, "generated configure scripts may use any license."),
    "bison-exception-2.2": ("Bison-exception-2.2", True, "generated parsers may use any license."),
    "linux-syscall-note": ("Linux-syscall-note", True, "programs using the kernel via system calls are not derived works."),
    "font-exception-2.0": ("Font-exception-2.0", True, "documents embedding the font are not covered by the GPL."),
    "lgpl-3.0-linking-exception": ("LGPL-3.0-linking-exception", True, "static linking without LGPL's relinking terms."),
    "universal-foss-exception-1.0": ("Universal-FOSS-exception-1.0", True, "combination with any OSI/FSF-approved code."),
    "wxwindows-exception-3.1": ("WxWindows-exception-3.1", True, "binaries of works using it may use any terms."),
    "openssl-exception": ("OpenSSL-exception", False, "linking with OpenSSL despite its GPL-incompatible license."),
}
_DEPRECATED = {"gpl-2.0": "GPL-2.0-only", "gpl-2.0+": "GPL-2.0-or-later", "gpl-3.0": "GPL-3.0-only",
               "gpl-3.0+": "GPL-3.0-or-later", "lgpl-2.0": "LGPL-2.0-only", "lgpl-2.0+": "LGPL-2.0-or-later",
               "lgpl-2.1": "LGPL-2.1-only", "lgpl-2.1+": "LGPL-2.1-or-later", "lgpl-3.0": "LGPL-3.0-only",
               "lgpl-3.0+": "LGPL-3.0-or-later", "agpl-3.0": "AGPL-3.0-only"}
_AMBIG = "No '-only'/'-or-later' given: read as {id} (the deprecated SPDX id's meaning); use {later} if it says 'or any later version'."


def _lkey(text: str) -> str:
    """A loose key for license names: 'Apache License, Version 2.0' and 'apache-2' -> 'apache2'."""
    t = text.lower().replace("licence", "license")
    t = re.sub(r"\b(?:the|license|licensed|version|ver|v)\b\.?", " ", t)
    t = re.sub(r"(?<=[a-z])v(?=\d)", "", t)
    t = re.sub(r"[^a-z0-9+.]", "", t)
    t = re.sub(r"\.0(?![0-9])", "", t)
    return t.replace(".", "")


_ALIASES: Dict[str, Tuple[str, str]] = {}
for _lid, _row in LICENSES.items():
    for _text in (_lid, _row["name"]):
        _ALIASES.setdefault(_lkey(_text), (_lid, ""))
for _lid in _ONLY_TO_LATER:
    _ALIASES[_lkey(_lid.replace("-only", ""))] = (_lid, _AMBIG.format(id=_lid, later=_ONLY_TO_LATER[_lid]))
_NOVER = "No version given; read as {id}."
for _keys, _lid, _note in [
    ("expat mitx11 x11mit", "MIT", ""), ("apachesoftware asl2 apl2", "Apache-2.0", ""),
    ("apache", "Apache-2.0", _NOVER), ("newbsd modifiedbsd revisedbsd 3clausebsd bsd3", "BSD-3-Clause", ""),
    ("bsd", "BSD-3-Clause", "'BSD' alone is ambiguous (2-, 3- or 4-clause); read as BSD-3-Clause. Check the text."),
    ("simplifiedbsd freebsd 2clausebsd bsd2", "BSD-2-Clause", ""), ("originalbsd 4clausebsd bsd4", "BSD-4-Clause", ""),
    ("iscl", "ISC", ""), ("cc0", "CC0-1.0", ""), ("ofl", "OFL-1.1", _NOVER), ("psf pythonsoftwarefoundation",
                                                                            "PSF-2.0", ""),
    ("gpl gnugpl gnugeneralpublic", "GPL-2.0-or-later",
     "No GPL version given: the GPL then lets recipients pick any version, so read as GPL-2.0-or-later."),
    ("lgpl gnulgpl gnulessergeneralpublic", "LGPL-2.1-or-later", "No LGPL version given; read as LGPL-2.1-or-later."),
    ("agpl affero gnuagpl", "AGPL-3.0-or-later", "No AGPL version given; read as AGPL-3.0-or-later."),
    ("mpl mozilla", "MPL-2.0", _NOVER), ("epl eclipse", "EPL-2.0", _NOVER), ("cddl", "CDDL-1.0", _NOVER),
    ("eupl", "EUPL-1.2", _NOVER), ("osl", "OSL-3.0", _NOVER), ("afl", "AFL-3.0", _NOVER),
    ("artistic", "Artistic-2.0", _NOVER), ("boost boostsoftware", "BSL-1.0", ""),
    ("bsl", "BSL-1.0", "'BSL' usually means Boost (BSL-1.0); the Business Source License is BUSL-1.1."),
    ("bsl11 busl businesssource", "BUSL-1.1", ""), ("sspl serversidepublic", "SSPL-1.0", ""),
    ("elastic elv2", "Elastic-2.0", ""), ("ccby", "CC-BY-4.0", _NOVER), ("ccbysa", "CC-BY-SA-4.0", _NOVER),
    ("ccbync", "CC-BY-NC-4.0", _NOVER), ("zliblibpng zlibpng", "Zlib", ""), ("postgres", "PostgreSQL", ""),
    ("publicdomain", "Unlicense", "'Public domain' is not a license id; read as The Unlicense (no conditions)."),
    ("unlicensed proprietary commercial allrightsreserved closedsource otherproprietary none",
     "LicenseRef-Proprietary", "Proprietary/UNLICENSED (npm's UNLICENSED is not The Unlicense)."),
]:
    for _k in _keys.split():
        _ALIASES[_k] = (_lid, _note.format(id=_lid))


def _resolve_license(raw: str) -> Dict[str, Any]:
    """One license name or id -> {'raw', 'id' (or None), 'or_later', 'note'}."""
    text = raw.strip().strip("'\"`")
    if "::" in text:  # PyPI classifier
        text = text.rsplit("::", 1)[-1].strip()
    leaf: Dict[str, Any] = {"raw": raw.strip(), "id": None, "or_later": False, "note": ""}
    low = text.lower()
    if low in _LOWER_IDS:
        leaf["id"] = _LOWER_IDS[low]
        return leaf
    if low in _DEPRECATED:
        leaf.update(id=_DEPRECATED[low], note=f"'{text}' is a deprecated SPDX id for {_DEPRECATED[low]}.")
        return leaf
    if low.startswith("licenseref-"):
        leaf["note"] = "A custom LicenseRef: read the license text it points to."
        return leaf
    key = _lkey(text)
    later = key.endswith("+")
    candidates = [key.rstrip("+")] + [inner for inner in (_lkey(m) for m in re.findall(r"\(([^()]+)\)", text))]
    candidates += [c[3:] for c in list(candidates) if c.startswith("gnu")]
    for cand in candidates:
        later = later or cand.endswith("+")
        hit = _ALIASES.get(cand.rstrip("+"))
        if hit:
            lid, note = hit
            if later:
                if lid in _ONLY_TO_LATER or lid.endswith("-or-later"):
                    lid, note = _ONLY_TO_LATER.get(lid, lid), ""
                else:
                    leaf["or_later"] = True
            leaf.update(id=lid, note=note)
            return leaf
    return leaf


_OPERATORS = {"and": "AND", "or": "OR", "with": "WITH"}


def _parse_expression(text: str) -> Dict[str, Any]:
    """An SPDX expression (AND, OR, WITH, parentheses; multi-word names allowed) -> a tree of op/leaf nodes."""
    text = re.sub(r"\s+or\s+(?:any\s+)?later(?:\s+version)?", "+", text, flags=re.I)
    if "/" in text and " " not in text.strip():
        parts = text.split("/")
        if all(_resolve_license(p)["id"] for p in parts):
            text = " OR ".join(parts)
    if re.search(r"[\s()]", text.strip()):
        whole = _resolve_license(text)
        if whole["id"]:
            return whole
    tokens = re.findall(r"\(|\)|[^\s()]+", text)[:300]
    if not tokens:
        raise ToolError("Give a license, e.g. license='MIT' or 'Apache-2.0 OR MIT'.")
    pos = 0

    def peek() -> str:
        return tokens[pos] if pos < len(tokens) else ""

    def words() -> str:
        nonlocal pos
        out = []
        while pos < len(tokens) and tokens[pos] not in "()" and tokens[pos].lower() not in _OPERATORS:
            out.append(tokens[pos])
            pos += 1
        return " ".join(out)

    def atom(depth: int) -> Dict[str, Any]:
        nonlocal pos
        if depth > 20:
            raise ToolError("The license expression is nested too deeply.")
        if peek() == "(":
            pos += 1
            node = expr(depth + 1)
            if peek() != ")":
                raise ToolError("Unbalanced parentheses in the license expression.")
            pos += 1
            return node
        name = words()
        if not name:
            raise ToolError(f"Expected a license name in the expression near '{peek() or 'the end'}'.")
        node = _resolve_license(name)
        if peek().lower() == "with":
            pos += 1
            exc = words()
            known = EXCEPTIONS.get(exc.lower())
            node["exception"] = known[0] if known else exc
            if not known:
                node["note"] = (node["note"] + " " if node["note"] else "") + f"Unknown exception '{exc}'."
        return node

    def chain(op: str, sub: Any, depth: int) -> Dict[str, Any]:
        nonlocal pos
        args = [sub(depth)]
        while peek().lower() == op.lower():
            pos += 1
            args.append(sub(depth))
        return args[0] if len(args) == 1 else {"op": op, "args": args}

    def expr(depth: int) -> Dict[str, Any]:
        return chain("OR", lambda d: chain("AND", atom, d), depth)

    node = expr(0)
    if pos < len(tokens):
        raise ToolError(f"Unexpected '{tokens[pos]}' in the license expression.")
    return node


def _leaves(node: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [node] if "op" not in node else [leaf for arg in node["args"] for leaf in _leaves(arg)]


def _dnf(node: Dict[str, Any]) -> List[List[Dict[str, Any]]]:
    """Alternatives (OR) of license sets (AND), capped at 64."""
    if "op" not in node:
        return [[node]]
    parts = [_dnf(arg) for arg in node["args"]]
    if node["op"] == "OR":
        return [alt for part in parts for alt in part][:64]
    combos: List[List[Dict[str, Any]]] = [[]]
    for part in parts:
        combos = [c + alt for c in combos for alt in part][:64]
    return combos


def _label(leaf: Dict[str, Any]) -> str:
    text = leaf["id"] or leaf["raw"]
    if leaf.get("or_later"):
        text += "+"
    return text + (f" WITH {leaf['exception']}" if leaf.get("exception") else "")


def _render(node: Dict[str, Any], parent: str = "") -> str:
    if "op" not in node:
        return _label(node)
    text = f" {node['op']} ".join(_render(arg, node["op"]) for arg in node["args"])
    return f"({text})" if parent == "AND" and node["op"] == "OR" else text


def _spdx_index() -> Tuple[Dict[str, Dict[str, Any]], str]:
    try:
        data = http_get(SPDX_URL, cache_ttl=86400, timeout=10)
    except ToolError as exc:
        return {}, f"SPDX license list unavailable ({exc}); only the built-in table was used."
    index: Dict[str, Dict[str, Any]] = {}
    for row in data.get("licenses", []) if isinstance(data, dict) else []:
        lid = row.get("licenseId") if isinstance(row, dict) else None
        if lid:
            entry = {"id": lid, "name": row.get("name", ""), "osi_approved": bool(row.get("isOsiApproved")),
                     "fsf_libre": row.get("isFsfLibre"), "deprecated": bool(row.get("isDeprecatedLicenseId")),
                     "url": row.get("reference") or f"https://spdx.org/licenses/{lid}.html"}
            index[lid.lower()] = entry
            index.setdefault("name:" + _lkey(entry["name"]), entry)
    return index, ""


def _enrich(leaves: List[Dict[str, Any]], notes: List[str]) -> None:
    """Look up ids that are not in the table in SPDX's list (one cached request)."""
    missing = [leaf for leaf in leaves if leaf["id"] not in LICENSES]
    if not missing:
        return
    index, problem = _spdx_index()
    if problem:
        notes.append(problem)
    for leaf in missing:
        text = (leaf["id"] or leaf["raw"]).strip()
        hit = index.get(text.lower()) or index.get("name:" + _lkey(text))
        if hit:
            leaf["id"], leaf["spdx"] = hit["id"], hit
        elif not leaf["id"]:
            pool = list(LICENSES) + [v["id"] for k, v in index.items() if not k.startswith("name:")]
            close = difflib.get_close_matches(text, pool, n=3, cutoff=0.6)
            leaf["note"] = (f"'{text}' is not a known license" + (f"; did you mean {', '.join(close)}?" if close else
                                                                 "; give its SPDX id."))


def _license_card(leaf: Dict[str, Any]) -> Dict[str, Any]:
    lic = LICENSES.get(leaf["id"] or "")
    card: Dict[str, Any] = {"input": leaf["raw"]}
    if lic:
        card.update(id=lic["id"], name=lic["name"], kind=lic["kind"], copyleft=lic["copyleft"],
                    osi_approved=lic["osi_approved"], fsf_libre=lic["fsf_libre"], patent_grant=lic["patent_grant"],
                    permissions=[PERMISSIONS[p] for p in lic["permissions"]],
                    conditions=[CONDITIONS[c] for c in lic["conditions"]],
                    limitations=[LIMITATIONS[x] for x in lic["limitations"]], summary=lic["summary"])
        if not lic["id"].startswith("LicenseRef"):
            card["url"] = f"https://spdx.org/licenses/{lic['id']}.html"
    elif leaf.get("spdx"):
        spdx = leaf["spdx"]
        card.update(id=spdx["id"], name=spdx["name"], osi_approved=spdx["osi_approved"], fsf_libre=spdx["fsf_libre"],
                    deprecated=spdx["deprecated"], url=spdx["url"],
                    summary="In SPDX's list but not the built-in table: read the text for its terms.")
    else:
        card["id"] = None
    if leaf.get("or_later"):
        card["or_later"] = True
    if leaf.get("exception"):
        exc = EXCEPTIONS.get(leaf["exception"].lower())
        card["exception"] = {"id": leaf["exception"], "effect": exc[2] if exc else "Unknown exception: read it."}
    if leaf.get("note"):
        card["note"] = leaf["note"].strip()
    return card


# --- compatibility --------------------------------------------------------- #
_GNU = {"GPL-2.0-only": ("GPL", {2}), "GPL-2.0-or-later": ("GPL", {2, 3}), "GPL-3.0-only": ("GPL", {3}),
        "GPL-3.0-or-later": ("GPL", {3}), "AGPL-3.0-only": ("AGPL", {3}), "AGPL-3.0-or-later": ("AGPL", {3}),
        "LGPL-2.0-only": ("LGPL", {2, 3}), "LGPL-2.0-or-later": ("LGPL", {2, 3}), "LGPL-2.1-only": ("LGPL", {2, 3}),
        "LGPL-2.1-or-later": ("LGPL", {2, 3}), "LGPL-3.0-only": ("LGPL", {3}), "LGPL-3.0-or-later": ("LGPL", {3})}
_GPL_INCOMPATIBLE = {"BSD-4-Clause", "AFL-3.0", "EPL-1.0", "MPL-1.1", "CDDL-1.0", "CDDL-1.1", "MS-PL", "MS-RL",
                     "OSL-3.0"}
_GPL2_INCOMPATIBLE = {"Apache-2.0", "ECL-2.0"}
_EUPL_COMPATIBLE = {"GPL-2.0-only", "GPL-2.0-or-later", "GPL-3.0-only", "GPL-3.0-or-later", "AGPL-3.0-only",
                    "AGPL-3.0-or-later", "LGPL-2.1-only", "LGPL-2.1-or-later", "LGPL-3.0-only", "LGPL-3.0-or-later",
                    "MPL-2.0", "EPL-1.0", "OSL-3.0", "EUPL-1.2"}
_TARGET = {"GPL-2.0-only": "GPL-2.0", "GPL-2.0-or-later": "GPL-2.0-or-later or GPL-3.0",
           "GPL-3.0-only": "GPL-3.0 (or AGPL-3.0)", "GPL-3.0-or-later": "GPL-3.0 (or AGPL-3.0)",
           "AGPL-3.0-only": "AGPL-3.0", "AGPL-3.0-or-later": "AGPL-3.0", "EUPL-1.2": "EUPL-1.2 or a license in "
           "its compatibility list", "OSL-3.0": "OSL-3.0", "CC-BY-SA-4.0": "CC-BY-SA-4.0 or GPL-3.0"}
_VERDICT_RANK = {"ok": 0, "conditions": 1, "review": 2, "conflict": 3}
_DIST = {"network": ("saas", "network", "web", "service", "server", "hosted", "cloud", "api", "online"),
         "internal": ("internal", "private", "personal", "local", "inhouse", "in-house", "none", "no")}
_SHIPPING = ("They apply as soon as you ship it (desktop/mobile apps, on-premises installs, containers or devices "
             "given to others).")


def _obligations(lic: Dict[str, Any]) -> str:
    conds = [c for c in lic["conditions"] if c in OBLIGATIONS]
    if "same-lib" in conds or "same-file" in conds:
        conds = [c for c in conds if c != "disclose"]
    text = "; ".join(OBLIGATIONS[c] for c in conds)
    return text + ("; keep its NOTICE file" if lic["id"] in _GPL2_INCOMPATIBLE else "")


def _gnu_pair(did: str, pid: str) -> Optional[Tuple[str, str]]:
    (dk, dv), (pk, pv) = _GNU[did], _GNU[pid]
    if pk == "LGPL":
        return ("conditions", "Both LGPL: keep the dependency's LGPL terms (source of its changes, relinking).") \
            if dk == "LGPL" else None
    common = dv & pv
    if dk == "LGPL":
        if common:
            return "conditions", f"A {pid} program may use {did} libraries; " + OBLIGATIONS["same-lib"] + "."
        return "conflict", (f"{did} code can only be relicensed under GPL-3.0, which a GPL-2.0-only program cannot "
                            "accept (FSF compatibility matrix). License the project GPL-2.0-or-later or replace it.")
    if not common:
        fix = "ask for GPL-2.0-or-later or replace it" if did == "GPL-2.0-only" else \
            "license the project GPL-2.0-or-later (the combination is then GPL-3.0) or replace it"
        return "conflict", f"{did} and {pid} terms cannot both be met in one program; {fix}."
    parts = []
    if dk == "AGPL" and pk == "GPL":
        parts.append("GPL-3.0 section 13 allows combining with AGPL-3.0 code, but the AGPL network clause then "
                     "applies: network users must be offered the source.")
    elif dk == "GPL" and pk == "AGPL":
        parts.append("AGPL-3.0 section 13 allows combining with GPL-3.0 code.")
    if common != pv:
        parts.append(f"The combination can only be distributed under GPL-{max(common)}.0 terms.")
    return "conditions", " ".join(parts) or f"Same license family: distribute the whole under {pid} with source."


def _judge(dep: Dict[str, Any], proj: Dict[str, Any], dist: str) -> Tuple[str, str]:
    did, pid = dep["id"], proj["id"]
    pname = "your proprietary license" if pid == "LicenseRef-Proprietary" else pid
    d = LICENSES.get(did or "")
    if d is None:
        if dep.get("spdx"):
            return "review", (f"{did} ({dep['spdx']['name']}) is in SPDX's list but not the built-in table; "
                              "compatibility was not assessed.")
        return "review", f"'{dep['raw']}' is not a recognized license; find its SPDX id and check again."
    exc = EXCEPTIONS.get((dep.get("exception") or "").lower())
    if did == pid and not dep.get("exception"):
        return ("ok" if not _obligations(d) else "conditions"), "Same license as the project."
    kind, cl = d["kind"], d["copyleft"]
    if kind == "proprietary":
        return "review", "Proprietary/UNLICENSED: using or shipping it needs a license from its owner."
    if kind == "non-commercial":
        return "review", f"{did} forbids commercial use and is not an open-source license."
    if kind == "restricted":
        return "review", f"{did}: {d['summary']}"
    if did == "SSPL-1.0":
        if dist == "internal":
            return "review", "Internal use is allowed, but offering it as a service triggers SSPL's service clause."
        return "conflict", ("SSPL: offering it as a service requires releasing the source of the whole service stack "
                            "under SSPL, and distributing a work based on it requires SSPL for the whole.")
    if did == "BUSL-1.1":
        return "review", "BUSL-1.1: production use only as its Additional Use Grant allows until the Change Date."
    if did == "Elastic-2.0":
        return ("review", "Elastic-2.0 forbids offering it to others as a hosted/managed service.") \
            if dist == "network" else ("conditions", "Keep its notices and don't bypass license-key features.")
    if did in _GNU and pid in _GNU:
        pair = _gnu_pair(did, pid)
        if pair:
            return pair
    p_gpl = pid in _GNU and _GNU[pid][0] != "LGPL"
    if pid == "GPL-2.0-only" and did in _GPL2_INCOMPATIBLE and dep.get("exception") != "LLVM-exception":
        return "conflict", (f"{did}'s patent-termination and indemnity terms are restrictions GPL-2.0 does not allow "
                            "(FSF). License the project GPL-2.0-or-later (combined work then GPL-3.0) or replace it.")
    if p_gpl:
        if did in _GPL_INCOMPATIBLE:
            return "conflict", (f"{did} is incompatible with the GPL (FSF): code under both cannot form one program. "
                                "Replace it or keep it a separate program.")
        if did == "EPL-2.0":
            return "review", "EPL-2.0 combines with GPL code only if it names GPL-2.0+ as a Secondary License."
        if did == "CC-BY-SA-4.0":
            return ("conditions", "CC-BY-SA-4.0 is one-way compatible with GPL-3.0.") if 3 in _GNU[pid][1] else \
                ("conflict", "CC-BY-SA-4.0 is compatible only with GPL-3.0, not GPL-2.0-only.")
        if did == "EUPL-1.2":
            return "conditions", f"EUPL-1.2's compatibility clause allows distributing the combination under {pid}."
        if did == "MPL-2.0":
            return "conditions", ("MPL-2.0 allows GPL combination (Secondary License) unless its files say "
                                  "'Incompatible With Secondary Licenses'; keep MPL files' source available.")
    if cl == "none" or (cl == "weak" and p_gpl):
        duties = _obligations(d)
        if not duties:
            return "ok", "No conditions."
        if dist == "internal":
            return "ok", "Its notice terms apply only to copies you give to others."
        if dist == "network" and cl == "none":
            return "ok", "Notice terms apply to copies you distribute (JavaScript sent to browsers counts)."
        return "conditions", f"Allowed; {duties}."
    if cl == "weak":
        if dist != "distributed":
            return "ok", f"{did}'s weak copyleft applies only when you distribute. " + _SHIPPING
        return "conditions", f"Allowed as a separate library/files; {_obligations(d)}."
    if did == "EUPL-1.2" and pid in _EUPL_COMPATIBLE:
        return "conditions", f"EUPL-1.2's compatibility clause allows distributing the combination under {pid}."
    if did == "CC-BY-SA-4.0":
        return "review", ("Share-alike: adaptations of the material must be CC-BY-SA; bundling unmodified content "
                          "next to code is usually fine. Check how it is used.")
    network = cl == "network"
    if not (dist == "distributed" or (network and dist == "network")):
        if network:
            return "conditions", ("No obligations while only used internally, but if you modify it, everyone who "
                                  "uses it over a network (employees included) must be offered the source.")
        return "ok", f"{did}'s copyleft applies only when you distribute the software. " + _SHIPPING
    target = _TARGET.get(did, did)
    if exc and exc[1]:
        return "conditions", f"Allowed through the {exc[0]}: {exc[2]} Changes to it stay under {did}."
    if network and dist == "network":
        return "conflict", (f"{did} is network copyleft: letting users interact with it over a network requires "
                            f"offering the complete source of the combined program under {target}, not {pname}.")
    return "conflict", (f"{did} is {cl} copyleft: distributing your program with it (linked statically or "
                        f"dynamically, per the FSF) requires the whole program under {target} with source. Your own "
                        f"code can stay {pname}, but the combination cannot be shipped under those terms. Options: "
                        f"relicense the program, replace the dependency, or run it as a separate program.")


def _governing(alternative: List[Dict[str, Any]]) -> Dict[str, Any]:
    return max(alternative, key=lambda leaf: _COPYLEFT_RANK.get(LICENSES.get(leaf["id"] or "", {})
                                                              .get("copyleft", "none"), 0))


def _judge_expression(dep_alts: List[List[Dict[str, Any]]], proj_alts: List[List[Dict[str, Any]]],
                      dist: str) -> Tuple[str, str, str]:
    """Worst over the project's alternatives of the best dependency alternative -> (verdict, reason, choice)."""
    worst: Tuple[str, str, str] = ("ok", "", "")
    for palt in proj_alts:
        proj = _governing(palt)
        best: Optional[Tuple[str, str, str]] = None
        for dalt in dep_alts:
            results = [_judge(leaf, proj, dist) for leaf in dalt]
            verdict, reason = max(results, key=lambda r: _VERDICT_RANK[r[0]])
            choice = " AND ".join(_label(leaf) for leaf in dalt)
            if best is None or _VERDICT_RANK[verdict] < _VERDICT_RANK[best[0]]:
                best = (verdict, reason, choice)
        if best and _VERDICT_RANK[best[0]] >= _VERDICT_RANK[worst[0]]:
            worst = best
    return worst


def _dependency_items(dependencies: Any) -> List[Tuple[str, str]]:
    if isinstance(dependencies, str):
        text = dependencies.strip()
        if text[:1] in "[{":
            try:
                return _dependency_items(json.loads(text))
            except ValueError:
                pass
        dependencies = [p for p in re.split(r"[\n;,]+", text) if p.strip()]
    items: List[Tuple[str, str]] = []
    if isinstance(dependencies, dict):
        for name, lic in dependencies.items():
            if isinstance(lic, dict):
                lic = lic.get("license") or lic.get("licenses") or ""
            if isinstance(lic, (list, tuple)):
                lic = " AND ".join(str(x) for x in lic)
            items.append((str(name), str(lic)))
    elif isinstance(dependencies, (list, tuple)):
        for entry in dependencies:
            if isinstance(entry, dict):
                lic = entry.get("license") or entry.get("licenses") or entry.get("spdx") or ""
                if isinstance(lic, (list, tuple)):
                    lic = " AND ".join(str(x) for x in lic)
                items.append((str(entry.get("name") or entry.get("package") or ""), str(lic)))
            elif isinstance(entry, str) and entry.strip():
                m = re.match(r"^\s*([^:=()\s][^:=()]*?)\s*[:=]\s*(.+)$", entry)
                items.append((m.group(1), m.group(2).strip()) if m else ("", entry.strip()))
    return [(n, lic) for n, lic in items if lic.strip()][:300]


class License_Info_Tool(BaseTool):
    tool_category = "Packages"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="License_Info_Tool",
            tool_description=(
                "Explains open-source licenses and SPDX expressions ('MIT OR Apache-2.0', 'GPL-2.0-or-later WITH "
                "Classpath-exception-2.0', 'GPLv3'): permissions, conditions, limitations, copyleft strength, OSI "
                "approval and patent grant. action='compatibility' checks a project's license against dependency "
                "licenses and flags conflicts (GPL in an MIT app, AGPL on a SaaS, Apache-2.0 with GPL-2.0-only). "
                "Not legal advice. To find which license a package has, use Package_Intelligence_Tool first."),
            tool_version="1.0.0",
            input_types={
                "action": "str - 'info' (default): explain licenses; 'compatibility': check dependencies against "
                          "project_license; 'list': known licenses, filtered by `license`.",
                "license": "str - For info: an SPDX id, expression or common name; several comma-separated to "
                           "compare. For list: a filter such as 'copyleft', 'permissive' or 'gpl'.",
                "project_license": "str - For compatibility: the license you ship your project under, e.g. 'MIT', "
                                   "'GPL-3.0-or-later' or 'proprietary'.",
                "dependencies": "dict | list | str - For compatibility: {'name': 'license'}, ['name: license'], "
                                "[{'name':..., 'license':...}] or 'lodash: MIT, readline: GPL-3.0-only'.",
                "distribution": "str - 'distributed' (default: you ship apps/binaries/source), 'network' (SaaS, "
                                "nothing shipped) or 'internal' (used only inside your organization).",
            },
            output_type=("dict - info: {'expression', 'options', 'licenses': [{id, name, kind, copyleft, "
                         "osi_approved, patent_grant, permissions, conditions, limitations, summary}]}; "
                         "compatibility: {'verdict', 'by_license': [{license, verdict, reason, dependencies}], "
                         "'conflicts', 'needs_review', 'disclaimer'}; {'error': ...} on failure."),
            demo_commands=[
                {"command": 'execution = tool.execute(license="MIT OR Apache-2.0")',
                 "description": "Explain a dual license and which option is more permissive."},
                {"command": 'execution = tool.execute(action="compatibility", project_license="MIT", '
                            'dependencies={"readline": "GPL-3.0-only", "lodash": "MIT", "mongo-x": "AGPL-3.0"})',
                 "description": "Can an MIT app ship with these dependencies?"},
                {"command": 'execution = tool.execute(action="compatibility", project_license="proprietary", '
                            'dependencies="ghostscript: AGPL-3.0-or-later", distribution="network")',
                 "description": "Check AGPL use in a SaaS product."},
                {"command": 'execution = tool.execute(action="list", license="weak copyleft")',
                 "description": "List weak-copyleft licenses."},
            ],
            user_metadata={
                "limitation": "Built-in rules cover ~55 common licenses and FSF/OSI compatibility guidance; other "
                              "SPDX ids get only name/OSI facts. It cannot read custom license texts, and it is not "
                              "legal advice.",
                "best_practice": "Pass SPDX ids or expressions from Package_Intelligence_Tool or package metadata; "
                                 "list only dependencies you ship (build/test tools are usually not distributed) and "
                                 "set distribution to how the software reaches users.",
            },
        )

    def execute(self, action: str = "info", license: str = "", project_license: str = "",
                dependencies: Any = None, distribution: str = "distributed") -> Dict[str, Any]:
        action = (action or "info").strip().lower()
        try:
            if action in ("compatibility", "compat", "check"):
                return self._compatibility(project_license, dependencies, distribution)
            if action == "list":
                return self._list(license)
            if action not in ("info", "explain", "compare"):
                return error_result("action must be 'info', 'compatibility' or 'list'.")
            return self._info(license)
        except ToolError as exc:
            return error_result(str(exc))

    @staticmethod
    def _info(text: Any) -> Dict[str, Any]:
        text = " ".join(_as_list(text, 20, r"[\n]+")) if isinstance(text, (list, tuple)) else str(text or "")
        if not text.strip():
            return error_result("Give a license, e.g. license='MIT' or license='GPL-3.0-or-later'.")
        whole = _resolve_license(re.sub(r"\s+or\s+(?:any\s+)?later(?:\s+version)?", "+", text, flags=re.I))
        parts = [text] if whole["id"] else [p for p in re.split(r"[,;\n]+", text) if p.strip()][:8]
        notes: List[str] = []
        results = []
        for part in parts:
            tree = _parse_expression(clip(part, 500))
            leaves = _leaves(tree)[:12]
            _enrich(leaves, notes)
            alts = _dnf(tree)
            entry: Dict[str, Any] = {"expression": _render(tree)}
            if len(alts) > 1 or "op" in tree:
                entry["options"] = [" AND ".join(_label(x) for x in alt) for alt in alts]
                entry["meaning"] = ("Choose one of the options." if len(alts) > 1 else
                                    "All of these licenses apply at once.")
                if len(alts) > 1:
                    best = min(alts, key=lambda alt: max(_COPYLEFT_RANK.get(LICENSES.get(x["id"] or "", {})
                                                                            .get("copyleft", "strong"), 2)
                                                         for x in alt))
                    entry["most_permissive_option"] = " AND ".join(_label(x) for x in best)
            seen, cards = set(), []
            for leaf in leaves:
                if _label(leaf) not in seen:
                    seen.add(_label(leaf))
                    cards.append(_license_card(leaf))
            entry["licenses"] = cards
            results.append(entry)
        out: Dict[str, Any] = results[0] if len(results) == 1 else {"compared": results}
        if notes:
            out["notes"] = sorted(set(notes))
        out["disclaimer"] = DISCLAIMER
        return out

    @staticmethod
    def _list(query: Any) -> Dict[str, Any]:
        q = re.sub(r"[\s_-]+", "", str(query or "").lower())
        rows = [{"id": lic["id"], "name": lic["name"], "kind": lic["kind"], "copyleft": lic["copyleft"],
                 "osi_approved": lic["osi_approved"]} for lic in LICENSES.values()
                if not q or q in re.sub(r"[\s_-]+", "", " ".join([lic["id"], lic["name"], lic["kind"],
                                                                  lic["copyleft"] + "copyleft"]).lower())]
        out: Dict[str, Any] = {"count": len(rows), "licenses": rows,
                               "exceptions": [e[0] for e in EXCEPTIONS.values()] if not q else None}
        if q and len(rows) < 3:
            index, problem = _spdx_index()
            extra = [v for k, v in index.items() if not k.startswith("name:") and v["id"] not in LICENSES
                     and q in re.sub(r"[\s_-]+", "", (v["id"] + v["name"]).lower())][:20]
            out["spdx_matches"] = [{"id": v["id"], "name": v["name"], "osi_approved": v["osi_approved"]}
                                   for v in extra]
            if problem:
                out["note"] = problem
        out["source"] = "built-in table (choosealicense.com-style) + SPDX license list"
        return {k: v for k, v in out.items() if v is not None}

    @staticmethod
    def _compatibility(project_license: str, dependencies: Any, distribution: str) -> Dict[str, Any]:
        if not str(project_license or "").strip():
            return error_result("Give project_license, the license you distribute under (e.g. 'MIT').")
        items = _dependency_items(dependencies)
        if not items:
            return error_result("Give dependencies with their licenses, e.g. {'readline': 'GPL-3.0-only'}.")
        dist_raw = re.sub(r"\s+", "", str(distribution or "distributed").lower())
        dist = next((k for k, words in _DIST.items() if dist_raw in words), "distributed")
        notes: List[str] = []
        proj_tree = _parse_expression(clip(str(project_license), 300))
        proj_leaves = _leaves(proj_tree)
        _enrich(proj_leaves, notes)
        unknown = [leaf["raw"] for leaf in proj_leaves if leaf["id"] not in LICENSES]
        if unknown:
            return error_result(f"Project license '{unknown[0]}' is not in the built-in table; give an SPDX id such "
                                "as MIT, Apache-2.0, GPL-3.0-or-later or 'proprietary'.")
        proj_alts = _dnf(proj_tree)
        groups: Dict[str, Dict[str, Any]] = {}
        trees: Dict[str, Any] = {}
        for name, lic in items:
            key = lic.strip()
            if key not in trees:
                try:
                    trees[key] = _parse_expression(clip(key, 300))
                except ToolError as exc:
                    trees[key] = str(exc)
            groups.setdefault(key, {"names": [], "count": 0})
            groups[key]["count"] += 1
            if name:
                groups[key]["names"].append(name)
        all_leaves = [leaf for tree in trees.values() if isinstance(tree, dict) for leaf in _leaves(tree)]
        _enrich(all_leaves, notes)
        rows = []
        for key, group in groups.items():
            tree = trees[key]
            row: Dict[str, Any] = {"license": key}
            if isinstance(tree, str):
                row.update(verdict="review", reason=tree)
            else:
                row["license"] = _render(tree)
                alts = _dnf(tree)
                verdict, reason, choice = _judge_expression(alts, proj_alts, dist)
                row.update(verdict=verdict, reason=reason)
                if len(alts) > 1:
                    row["choose"] = choice
            row["count"] = group["count"]
            if group["names"]:
                row["dependencies"] = group["names"][:15]
            rows.append(row)
        rows.sort(key=lambda r: -_VERDICT_RANK[r["verdict"]])
        tally = Counter(r["verdict"] for r in rows for _ in range(r["count"]))
        verdict = rows[0]["verdict"] if rows else "ok"
        if dist == "distributed":
            notes.append("Build/test-only tools are usually not distributed with your program; list shipped "
                         "dependencies (and their transitive ones) for a precise answer.")
        return {"project_license": _render(proj_tree), "distribution": dist, "verdict": verdict,
                "summary": f"{tally['conflict']} conflict(s), {tally['review']} to review, {tally['conditions']} "
                           f"allowed with conditions, {tally['ok']} fine ({sum(tally.values())} dependencies).",
                "conflicts": tally["conflict"], "needs_review": tally["review"], "by_license": rows[:40],
                "notes": sorted(set(notes)), "disclaimer": DISCLAIMER}


# --------------------------------------------------------------------------- #
# .gitignore templates and matching
# --------------------------------------------------------------------------- #
GITIGNORE_RAW = "https://raw.githubusercontent.com/github/gitignore/main/"
_ROOT_TEMPLATES = (
    "Actionscript Ada Agda Android Angular AppEngine AppceleratorTitanium ArchLinuxPackages Autotools Ballerina C C++ "
    "CMake CUDA ChefCookbook Clojure CodeIgniter CommonLisp Composer Concrete5 Coq CraftCMS D Dart Delphi Deno Drupal "
    "Elisp Elixir Elm Erlang Fancy Firebase Flutter ForceDotCom Fortran FuelPHP GWT Gcov GitBook GitHubPages Gleam Go "
    "Godot Gradle Grails HIP Haskell Haxe IGORPro Idris JBoss JENKINS_HOME Java Jekyll Joomla Julia KiCad Kohana "
    "Kotlin LabVIEW Laravel Leiningen Lilypond Lithium Lua Luau Magento Maven Mercury MetaProgrammingSystem Modelica "
    "Nanoc Nextjs Nim Node OCaml Objective-C Opa OpenCart Packer Perl Phalcon Prestashop Processing Python Qooxdoo Qt "
    "R ROS Racket Rails Raku RhodesRhomobile Ruby Rust SCons Salesforce Sass Scala Scheme SeamGen SketchUp Smalltalk "
    "Stella SugarCRM Swift Symfony SymphonyCMS TeX Terraform Textpattern TwinCAT3 Typo3 Unity UnrealEngine VVVV "
    "VisualStudio Waf WordPress Xojo Yii ZendFramework Zig").split()
_GLOBAL_TEMPLATES = (
    "Anjuta Ansible Archives Backup Bazaar CVS Calabash Cloud9 Diff Dropbox Eclipse Emacs Espresso FlexBuilder GPG "
    "Images JetBrains KDevelop4 Kate Lazarus LibreOffice Linux MATLAB Mercurial MicrosoftOffice Momentics NetBeans "
    "NotepadPP Octave Patch Redis SVN SublimeText Syncthing Tags TextMate Vagrant Vim VirtualEnv VisualStudioCode "
    "Windows Xcode macOS").split()
_COMMUNITY_TEMPLATES = ["Python/JupyterNotebooks", "JavaScript/Vue", "Golang/Hugo", "Python/Nikola", "AWS/CDK",
                        "Bazel", "OpenSSL", "Terragrunt"]


def _gkey(text: str) -> str:
    text = text.strip().lower()
    text = text[:-10] if text.endswith(".gitignore") else text
    return re.sub(r"[\s_.\-]+", "", text)


_TEMPLATES: Dict[str, Tuple[str, str]] = {}  # key -> (title, path)
for _n in _ROOT_TEMPLATES:
    _TEMPLATES[_gkey(_n)] = (_n, f"{_n}.gitignore")
for _n in _GLOBAL_TEMPLATES:
    _TEMPLATES[_gkey(_n)] = (_n, f"Global/{_n}.gitignore")
for _n in _COMMUNITY_TEMPLATES:
    _TEMPLATES[_gkey(_n.rsplit("/", 1)[-1])] = (_n.rsplit("/", 1)[-1], f"community/{_n}.gitignore")
for _keys, _target in [
    ("py pip pypi django flask fastapi poetry pipenv uv conda", "python"),
    ("nodejs javascript js typescript ts npm yarn pnpm react express nest nestjs svelte", "node"),
    ("next", "nextjs"), ("golang", "go"), ("cargo", "rust"), ("unity3d", "unity"),
    ("unreal ue4 ue5", "unrealengine"), ("tf hcl opentofu", "terraform"), ("cpp cxx", "c++"),
    ("csharp c# dotnet net vs aspnet fsharp vbnet", "visualstudio"), ("objc objectivec", "objective-c"),
    ("ios", "swift"), ("ror rubyonrails", "rails"), ("php", "composer"), ("wp", "wordpress"), ("kt", "kotlin"),
    ("mvn", "maven"), ("stack cabal", "haskell"), ("phoenix", "elixir"), ("latex", "tex"), ("dlang", "d"),
    ("scss", "sass"), ("rstats", "r"), ("jupyter ipynb notebooks notebook", "jupyternotebooks"),
    ("mac osx darwin apple", "macos"), ("win", "windows"), ("vscode code", "visualstudiocode"),
    ("intellij idea pycharm webstorm goland rider clion phpstorm rubymine androidstudio", "jetbrains"),
    ("neovim nvim", "vim"), ("sublime", "sublimetext"), ("venv", "virtualenv"), ("hg", "mercurial"),
    ("office", "microsoftoffice"), ("jenkins", "jenkinshome")]:
    for _k in _keys.split():
        _TEMPLATES[_gkey(_k)] = _TEMPLATES[_gkey(_target)]


class _Rule:
    __slots__ = ("line", "text", "negate", "dir_only", "anchored", "regex")

    def __init__(self, line: int, text: str, negate: bool, dir_only: bool, anchored: bool, regex: Any) -> None:
        self.line, self.text, self.negate, self.dir_only, self.anchored, self.regex = \
            line, text, negate, dir_only, anchored, regex


_POSIX = {"alpha": "a-zA-Z", "digit": "0-9", "alnum": "a-zA-Z0-9", "upper": "A-Z", "lower": "a-z",
          "space": r" \t\n\r\f\v", "xdigit": "0-9A-Fa-f", "blank": r" \t", "punct": re.escape("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")}


def _glob_to_regex(pat: str) -> str:
    """git's wildmatch (with FNM_PATHNAME) as a regex: *, ?, [...], ** segments and backslash escapes."""
    out, i, n = [], 0, len(pat)
    while i < n:
        c = pat[i]
        if c == "*":
            j = i
            while j < n and pat[j] == "*":
                j += 1
            if j - i >= 2 and (i == 0 or pat[i - 1] == "/") and (j == n or pat[j] == "/"):
                if j == n:
                    out.append(".*")
                else:
                    out.append("(?:.*/)?")
                    j += 1
            else:
                out.append("[^/]*")
            i = j
            continue
        if c == "?":
            out.append("[^/]")
        elif c == "\\":
            out.append(re.escape(pat[i + 1]) if i + 1 < n else re.escape("\\"))
            i += 2
            continue
        elif c == "[":
            j, items, negate = i + 1, [], False
            if j < n and pat[j] in "!^":
                negate, j = True, j + 1
            first = True
            while j < n and (pat[j] != "]" or first):
                first = False
                if pat.startswith("[:", j) and ":]" in pat[j:]:
                    end = pat.index(":]", j)
                    items.append(_POSIX.get(pat[j + 2:end], ""))
                    j = end + 2
                    continue
                ch = pat[j + 1] if pat[j] == "\\" and j + 1 < n else pat[j]
                j += 2 if pat[j] == "\\" else 1
                if j + 1 < n and pat[j] == "-" and pat[j + 1] != "]":
                    hi = pat[j + 1]
                    items.append(f"{re.escape(ch)}-{re.escape(hi)}")
                    j += 2
                else:
                    items.append(re.escape(ch))
            if j >= n:  # no closing bracket: a literal '['
                out.append(re.escape("["))
            else:
                body = "".join(items)
                out.append(f"[^/{body}]" if negate else f"(?!/)[{body}]")
                i = j + 1
                continue
        else:
            out.append(re.escape(c))
        i += 1
    return "".join(out)


def _parse_gitignore(text: str, ignore_case: bool = False) -> Tuple[List[_Rule], List[str]]:
    rules, notes = [], []
    for number, raw in enumerate(text.splitlines()[:5000], 1):
        line = raw.rstrip("\r")
        stripped = line.rstrip(" ")
        if stripped != line and stripped.endswith("\\") and not stripped.endswith("\\\\"):
            stripped += " "
        line = stripped
        if not line or line.startswith("#"):
            continue
        negate = line.startswith("!")
        pat = line[1:] if negate else line
        dir_only = pat.endswith("/") and not pat.endswith("\\/")
        pat = pat.rstrip("/") if dir_only else pat
        if not pat:
            continue
        anchored = "/" in pat
        pat = pat[1:] if pat.startswith("/") else pat
        if len(pat) > 500 or pat.count("**") > 6:
            notes.append(f"Line {number} skipped: pattern too long or complex.")
            continue
        try:
            regex = re.compile(_glob_to_regex(pat), re.IGNORECASE if ignore_case else 0)
        except re.error:
            notes.append(f"Line {number} ('{clip(line, 60)}') is not a valid pattern and never matches.")
            continue
        rules.append(_Rule(number, line, negate, dir_only, anchored, regex))
    return rules, notes


def _matching(rules: List[_Rule], path: str, is_dir: bool) -> List[_Rule]:
    base = path.rsplit("/", 1)[-1]
    return [r for r in rules if (is_dir or not r.dir_only) and r.regex.fullmatch(path if r.anchored else base)]


def _check_path(rules: List[_Rule], path: str, is_dir: bool, cache: Dict[str, List[_Rule]]) -> Dict[str, Any]:
    parts = path.split("/")
    for k in range(1, len(parts)):
        parent = "/".join(parts[:k])
        if parent not in cache:
            cache[parent] = _matching(rules, parent, True)
        hits = cache[parent]
        if hits and not hits[-1].negate:
            rule = hits[-1]
            result = {"ignored": True, "rule": rule.text, "line": rule.line,
                      "reason": f"its parent directory '{parent}/' is ignored by line {rule.line}"}
            own = _matching(rules, path, is_dir)
            if own and own[-1].negate:
                result["reason"] += (f"; git does not look inside ignored directories, so '{own[-1].text}' (line "
                                     f"{own[-1].line}) cannot re-include it. Un-ignore the directory first, e.g. "
                                     f"'!{parent}/'.")
            return result
    hits = _matching(rules, path, is_dir)
    if not hits:
        return {"ignored": False, "rule": None, "reason": "no rule matches"}
    last = hits[-1]
    result = {"ignored": not last.negate, "rule": last.text, "line": last.line}
    if last.negate:
        earlier = [r for r in hits[:-1] if not r.negate]
        result["reason"] = f"re-included by line {last.line}" + (
            f", overriding '{earlier[-1].text}' (line {earlier[-1].line})" if earlier else "")
    else:
        result["reason"] = f"matched by line {last.line} (the last matching rule wins)"
    return result


def _rule_key(line: str) -> str:
    stripped = line.rstrip(" \r")
    return stripped + " " if stripped.endswith("\\") else stripped


class Gitignore_Template_Tool(BaseTool):
    tool_category = "Software engineering"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Gitignore_Template_Tool",
            tool_description=(
                "Builds .gitignore files from GitHub's official templates (github/gitignore): give names such as "
                "'python, node, macos, vscode' (case-insensitive, with aliases) and get one combined file with "
                "section headers and duplicate rules removed. action='check' tells which paths a .gitignore "
                "ignores and by which line, using git's rules (negation, dir/, anchors, **, last match wins, "
                "ignored parent directories)."),
            tool_version="1.0.0",
            input_types={
                "action": "str - 'get' (default): fetch and combine templates; 'check': test paths against a "
                          ".gitignore; 'list': template names and aliases.",
                "names": "str | list - Template names or aliases, comma-separated, e.g. 'python, node, macos, "
                         "jetbrains' (also 'Global/Xcode'). For check, used when `gitignore` is empty.",
                "gitignore": "str - For check: the .gitignore text (patterns relative to its directory).",
                "paths": "str | list - For check: paths relative to that directory; end directories with '/', "
                         "e.g. ['build/', 'src/app.log', 'logs/keep.txt'] (at most 300).",
                "strip_comments": "bool - For get: drop comments and blank lines (default False).",
                "extra_rules": "str | list - For get: your own rules appended in a final section, e.g. '.env'.",
                "ignore_case": "bool - For check: match case-insensitively like core.ignorecase (default False).",
            },
            output_type=("dict - get: {'templates': [...], 'content': combined text, 'file': saved path, "
                         "'duplicates_removed'}; check: {'results': [{'path', 'ignored', 'rule', 'line', "
                         "'reason'}], 'ignored', 'not_ignored'}; list: {'templates': {...}, 'aliases': [...]}; "
                         "{'error': ...} on failure."),
            demo_commands=[
                {"command": 'execution = tool.execute(names="python, macos, vscode")',
                 "description": "A .gitignore for a Python project edited in VS Code on a Mac."},
                {"command": 'execution = tool.execute(action="check", gitignore="*.log\\n!keep.log\\nbuild/\\n", '
                            'paths=["app.log", "keep.log", "build/out.o", "src/build.py"])',
                 "description": "Which of these paths are ignored, and by which rule?"},
                {"command": 'execution = tool.execute(action="check", names="node", paths=["node_modules/x/y.js", '
                            '".env", "dist/"])', "description": "Test paths against a template."},
            ],
            user_metadata={
                "limitation": "Checks one .gitignore at a time (no nested .gitignore files, .git/info/exclude or "
                              "global excludes) and cannot tell files from directories unless paths end with '/'. "
                              "Templates come from raw.githubusercontent.com; unknown names are tried as given.",
                "best_practice": "Combine a language template with OS and editor templates; use check to debug why "
                                 "a file is (not) ignored before changing rules.",
            },
        )

    def execute(self, action: str = "get", names: Any = "", gitignore: str = "", paths: Any = None,
                strip_comments: Any = False, extra_rules: Any = None, ignore_case: Any = False) -> Dict[str, Any]:
        action = (action or "get").strip().lower()
        if action == "list":
            groups: Dict[str, List[str]] = {"languages_and_frameworks": [], "global": [], "community": []}
            for title, path in sorted(set(_TEMPLATES.values())):
                groups["global" if path.startswith("Global/") else "community" if path.startswith("community/")
                       else "languages_and_frameworks"].append(title)
            aliases = sorted(k for k, v in _TEMPLATES.items() if k != _gkey(v[0]))
            return {"templates": groups, "aliases": aliases, "source": "https://github.com/github/gitignore",
                    "note": "Other names in the repository are tried as given (raw URLs are case-sensitive)."}
        if action == "check":
            return self._check(names, gitignore, paths, _as_bool(ignore_case))
        if action not in ("get", "combine", "fetch"):
            return error_result("action must be 'get', 'check' or 'list'.")
        return self._get(names, _as_bool(strip_comments), extra_rules)

    @staticmethod
    def _fetch(names: Any) -> Tuple[List[Tuple[str, str, str]], List[str]]:
        found, problems = [], []
        for name in _as_list(names, 12):
            hit = _TEMPLATES.get(_gkey(name.split("/")[-1]))
            candidates = [hit] if hit else []
            if not hit:
                bare = re.sub(r"\.gitignore$", "", name.strip(), flags=re.I)
                if not re.fullmatch(r"[\w+#.\-/ ]{1,80}", bare) or ".." in bare:
                    problems.append(f"'{name}' is not a valid template name.")
                    continue
                candidates = [(bare.split("/")[-1], f"{bare}.gitignore")]
                if "/" not in bare:
                    candidates.append((bare, f"Global/{bare}.gitignore"))
            for title, path in candidates:
                if time_left(30) < 4:
                    problems.append(f"Stopped before '{name}': out of time.")
                    break
                try:
                    body = http_get(GITIGNORE_RAW + quote(path), as_json=False, cache_ttl=86400, timeout=10)
                except ToolError as exc:
                    if "404" not in str(exc):
                        problems.append(f"{title}: {exc}")
                        break
                    continue
                found.append((title, path, str(body)))
                break
            else:
                close = difflib.get_close_matches(_gkey(name), list(_TEMPLATES), n=3, cutoff=0.6)
                problems.append(f"No template named '{name}'" + (
                    f"; did you mean {', '.join(_TEMPLATES[c][0] for c in close)}?" if close else
                    "; see action='list'."))
        return found, problems

    def _get(self, names: Any, strip_comments: bool, extra_rules: Any) -> Dict[str, Any]:
        if not _as_list(names):
            return error_result("Give template names, e.g. names='python, macos'. See action='list'.")
        found, problems = self._fetch(names)
        extra = _as_list(extra_rules, 100, r"[\n,]+")
        if not found:
            return error_result(" ".join(problems) or "No template was found.")
        titles = [t for t, _, _ in dict.fromkeys(found)]
        lines = [f"# .gitignore combined from github/gitignore templates: {', '.join(titles)}",
                 "# https://github.com/github/gitignore"]
        seen: Dict[str, int] = {}
        last = {True: -1, False: -1}  # last index of a negated / positive rule
        index = removed = 0
        sections = [(t, f"https://github.com/github/gitignore/blob/main/{p}", b) for t, p, b in dict.fromkeys(found)]
        if extra:
            sections.append(("Project rules", "", "\n".join(extra)))
        for title, url, body in sections:
            lines += ["", f"### {title} ###"] + ([f"# {url}"] if url and not strip_comments else [])
            for raw in body.splitlines():
                line = raw.rstrip("\r")
                if not line.strip():
                    if not strip_comments and lines[-1] != "":
                        lines.append("")
                    continue
                if line.lstrip().startswith("#"):
                    if not strip_comments:
                        lines.append(line)
                    continue
                key = _rule_key(line)
                negate = key.startswith("!")
                if key in seen and last[not negate] < seen[key]:
                    removed += 1
                    continue
                lines.append(key)
                seen[key], last[negate] = index, index
                index += 1
        content = "\n".join(lines).rstrip() + "\n"
        filename = re.sub(r"[^\w+-]+", "_", "_".join(titles))[:60] + ".gitignore"
        path = os.path.join(self.ensure_output_dir(), filename)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)
        result: Dict[str, Any] = {
            "templates": [{"name": t, "url": f"https://github.com/github/gitignore/blob/main/{p}"} for t, p, _ in
                          dict.fromkeys(found)],
            "rules": index, "duplicates_removed": removed, "file": path, "content": clip(content, 6000),
            "source": "https://github.com/github/gitignore"}
        if len(content) > 6000:
            result["note"] = f"Content clipped; the full file is at {path}. strip_comments=True gives a shorter one."
        if problems:
            result["problems"] = problems
        return result

    def _check(self, names: Any, gitignore: str, paths: Any, ignore_case: bool) -> Dict[str, Any]:
        items = _as_list(paths, 300, r"[\n,]+")
        if not items:
            return error_result("Give paths to check, e.g. paths=['build/', 'src/app.log'].")
        text, source, problems = str(gitignore or ""), "given .gitignore", []
        if not text.strip():
            if not _as_list(names):
                return error_result("Give the .gitignore text in `gitignore` (or template names in `names`).")
            found, problems = self._fetch(names)
            if not found:
                return error_result(" ".join(problems) or "No template was found.")
            text = "\n".join(body for _, _, body in found)
            source = "templates: " + ", ".join(t for t, _, _ in found)
        if len(text) > 300_000:
            return error_result("The .gitignore is too long (over 300,000 characters).")
        rules, notes = _parse_gitignore(text, ignore_case)
        cache: Dict[str, List[_Rule]] = {}
        results = []
        for item in items:
            raw = item.strip().replace("\\", "/")
            is_dir = raw.endswith("/")
            path = re.sub(r"/+", "/", raw).strip("/")
            while path.startswith("./"):
                path = path[2:]
            if not path or ".." in path.split("/") or len(path) > 1024:
                results.append({"path": item, "error": "Give a path inside the repository (no '..')."})
                continue
            results.append({"path": item, **_check_path(rules, path, is_dir, cache)})
        ignored = sum(1 for r in results if r.get("ignored"))
        out: Dict[str, Any] = {"results": results, "ignored": ignored, "not_ignored": len(results) - ignored,
                               "rules": len(rules), "source": source}
        if notes or problems:
            out["notes"] = (notes + problems)[:20]
        return out


# --------------------------------------------------------------------------- #
# Dependency manifests
# --------------------------------------------------------------------------- #
_PI_ECOSYSTEMS = {"pypi", "npm", "go", "maven", "cargo", "nuget", "rubygems"}
_PEP508 = re.compile(r"^([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)\s*(?:\[([^\]]*)\])?\s*(.*)$", re.S)
_PEP440 = re.compile(r"(?:~=|===|==|!=|<=|>=|<|>)[A-Za-z0-9_.*+!-]+(?:,(?:~=|===|==|!=|<=|>=|<|>)[A-Za-z0-9_.*+!-]+)*")
_URLISH = re.compile(r"^(?:[a-z][\w+.-]*://|git\+|hg\+|svn\+|bzr\+|\.{0,2}/|[A-Za-z]:[\\/]|file:)", re.I)


def _pinned(eco: str, spec: str) -> bool:
    s = (spec or "").strip()
    if not s:
        return False
    if eco == "pypi":
        return bool(re.fullmatch(r"===?\s*[^,*\s]+", s))
    if eco == "npm":
        if s.startswith("npm:"):
            s = s.rsplit("@", 1)[-1] if "@" in s[5:] else ""
        return bool(re.search(r"#[0-9a-f]{7,40}$", s) or re.fullmatch(r"=?v?\d+\.\d+\.\d+(?:[-+][\w.+-]*)?", s))
    if eco == "go":
        return bool(re.fullmatch(r"v\d+\.\d+\.\d+\S*", s))
    if eco == "cargo":
        return bool(re.fullmatch(r"=\s*\d+\.\d+\.\d+\S*", s))
    if eco == "rubygems":
        return "," not in s and bool(re.fullmatch(r"(?:=\s*)?\d+(?:\.\w+)*", s))
    if eco == "packagist":
        return bool(re.fullmatch(r"(?:==?)?v?\d+(?:\.\d+){1,3}(?:-[\w.]+)?", s))
    if eco == "maven":
        return bool(re.match(r"\d", s)) and not re.search(r"[\[\](),+]|\$\{|latest|release|snapshot", s, re.I)
    return False


def _dep(eco: str, name: str, spec: str, scope: str, source: str, pinned: Optional[bool] = None,
         **extra: Any) -> Dict[str, Any]:
    spec = str(spec or "").strip()
    rec: Dict[str, Any] = {"ecosystem": eco, "name": str(name).strip(), "spec": spec,
                           "pinned": _pinned(eco, spec) if pinned is None else bool(pinned), "scope": scope,
                           "source": source}
    rec.update({k: v for k, v in extra.items() if v not in (None, "", [], {}, False)})
    return rec


def _json(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError as exc:
        raise ToolError(f"Invalid JSON: {exc}") from None


def _toml(text: str) -> Dict[str, Any]:
    if tomllib is None:
        raise ToolError("Parsing TOML files needs Python 3.11 or later (tomllib).")
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ToolError(f"Invalid TOML: {exc}") from None


def _url_dep(target: str, scope: str, source: str, **extra: Any) -> Dict[str, Any]:
    name = version = ""
    m = re.search(r"[#&]egg=([A-Za-z0-9._-]+)", target)
    if m:
        name = m.group(1)
    else:
        m = re.search(r"/([A-Za-z0-9][A-Za-z0-9._]*?)-(\d[\w.!+]*?)(?:\.tar\.gz|\.zip|\.tar\.bz2|-[\w.]+\.whl)", target)
        if m:
            name, version = m.group(1), m.group(2)
        else:
            tail = re.sub(r"(\.git)?(@[^/]*)?$", "", target.rstrip("/").split("#")[0]).rsplit("/", 1)[-1]
            name = tail or target
    vcs = target.lower().startswith(("git+", "hg+", "svn+", "bzr+"))
    pinned = bool(version) or bool(vcs and re.search(r"@[0-9a-f]{7,40}(?:#|$)", target))
    kind = "vcs" if vcs else "url" if "://" in target else "path"
    return _dep("pypi", name, "", scope, source, pinned=pinned, version=version, url=clip(target, 200), kind=kind,
                **extra)


def _pep508(text: str, scope: str, source: str, **extra: Any) -> Optional[Dict[str, Any]]:
    text = text.strip()
    if _URLISH.match(text):
        return _url_dep(text, scope, source, **extra)
    m = _PEP508.match(text)
    if not m:
        return None
    name, extras, rest = m.group(1), m.group(2), m.group(3).strip()
    url = markers = ""
    if rest.startswith("@"):
        um = re.match(r"^@\s*(\S+?)\s*(?:;\s*(.*))?$", rest)
        url, markers = (um.group(1), um.group(2) or "") if um else (rest[1:].strip(), "")
        spec = ""
    else:
        spec, _, markers = rest.partition(";")
        spec = re.sub(r"\s+", "", spec)
        if spec.startswith("(") and spec.endswith(")"):
            spec = spec[1:-1]
    rec = _dep("pypi", name, spec, scope, source, extras=[e.strip() for e in (extras or "").split(",") if e.strip()],
               markers=markers.strip(), url=clip(url, 200), **extra)
    if url:
        rec["pinned"] = bool(re.search(r"@[0-9a-f]{7,40}(?:#|$)", url) or re.search(r"-\d[\w.]*(?:\.tar\.gz|\.whl|\.zip)$", url))
    if spec and not _PEP440.fullmatch(spec):
        rec["note"] = "version spec not understood"
    return rec


def _parse_requirements(text: str, source: str) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    low = source.lower()
    scope = "dev" if re.search(r"dev|test|lint|doc|ci|type", low) else "build" if "build" in low else "runtime"
    deps, includes, options = [], [], []
    logical, buf, start = [], "", 1
    for number, line in enumerate(text.splitlines(), 1):
        if not buf:
            start = number
        if line.endswith("\\"):
            buf += line[:-1] + " "
            continue
        logical.append((start, buf + line))
        buf = ""
    if buf:
        logical.append((start, buf))
    for number, line in logical:
        line = re.sub(r"(^|\s)#.*$", "", line).strip()
        if not line:
            continue
        m = re.match(r"^(-r|--requirement|-c|--constraint)(?:\s+|=)(\S+)", line)
        if m:
            includes.append(("constraints " if m.group(1) in ("-c", "--constraint") else "") + m.group(2))
            continue
        m = re.match(r"^(?:-e|--editable)(?:\s+|=)(\S+)", line)
        if m:
            deps.append(_url_dep(m.group(1), scope, source, editable=True, line=number))
            continue
        if line.startswith("-"):
            options.append(clip(line, 100))
            continue
        hashes = re.findall(r"--hash[=\s]+(\S+)", line)
        line = re.sub(r"\s+--[\w-]+(?:[=\s]+\S+)?", "", line)
        rec = _pep508(line, scope, source, line=number, hashed=bool(hashes))
        if rec:
            deps.append(rec)
    info: Dict[str, Any] = {"includes": includes, "options": options[:10]}
    if includes:
        info["note"] = "Included files (-r/-c) are not read; pass them too (files=...)."
    return deps, info


def _poetry_entries(name: str, value: Any, scope: str, source: str, group: str = "") -> List[Dict[str, Any]]:
    out = []
    for item in value if isinstance(value, list) else [value]:
        if isinstance(item, str):
            item = {"version": item}
        if not isinstance(item, dict):
            continue
        spec = str(item.get("version", ""))
        exact = bool(re.fullmatch(r"(?:==?)?\s*\d[\w.]*", spec))
        out.append(_dep("pypi", name, spec, "optional" if item.get("optional") else scope, source,
                        pinned=exact or bool(item.get("rev")), group=group, extras=item.get("extras"),
                        markers=item.get("markers") or (f"python {item['python']}" if item.get("python") else ""),
                        url=item.get("git") or item.get("url") or item.get("path")))
    return out


def _parse_pyproject(text: str, source: str) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    data, deps, info = _toml(text), [], {}
    project = data.get("project") or {}
    if project.get("name"):
        info["project"] = f"{project.get('name')} {project.get('version', '')}".strip()
    if project.get("requires-python"):
        info["requires_python"] = project["requires-python"]

    def add(entries: Any, scope: str, group: str = "") -> None:
        for entry in entries or []:
            if isinstance(entry, str):
                rec = _pep508(entry, scope, source, group=group)
                if rec:
                    deps.append(rec)

    add(project.get("dependencies"), "runtime")
    for group, entries in (project.get("optional-dependencies") or {}).items():
        add(entries, "optional", group)
    for group, entries in (data.get("dependency-groups") or {}).items():
        add(entries, "dev", group)
    add((data.get("build-system") or {}).get("requires"), "build")
    tool = data.get("tool") or {}
    poetry = tool.get("poetry") or {}
    for name, value in (poetry.get("dependencies") or {}).items():
        if name.lower() == "python":
            info["requires_python"] = value if isinstance(value, str) else str(value)
        else:
            deps += _poetry_entries(name, value, "runtime", source)
    for name, value in (poetry.get("dev-dependencies") or {}).items():
        deps += _poetry_entries(name, value, "dev", source, "dev")
    for group, table in (poetry.get("group") or {}).items():
        for name, value in ((table or {}).get("dependencies") or {}).items():
            deps += _poetry_entries(name, value, "runtime" if group == "main" else "dev", source, group)
    for group, entries in ((tool.get("pdm") or {}).get("dev-dependencies") or {}).items():
        add(entries, "dev", group)
    add((tool.get("uv") or {}).get("dev-dependencies"), "dev")
    return deps, info


def _parse_pipfile(text: str, source: str) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    data, deps = _toml(text), []
    for section, table in data.items():
        if section in ("source", "requires", "scripts", "pipenv") or not isinstance(table, dict):
            continue
        scope = "runtime" if section == "packages" else "dev" if section == "dev-packages" else "optional"
        for name, value in table.items():
            item = value if isinstance(value, dict) else {"version": value}
            spec = "" if str(item.get("version", "")) == "*" else str(item.get("version", ""))
            deps.append(_dep("pypi", name, spec, scope, source, group="" if scope != "optional" else section,
                             extras=item.get("extras"), markers=item.get("markers"),
                             url=item.get("git") or item.get("path"), pinned=_pinned("pypi", spec) or bool(item.get("ref"))))
    return deps, {"requires": data.get("requires")} if data.get("requires") else {}


def _parse_pipfile_lock(text: str, source: str) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    data, deps = _json(text), []
    for section, scope in (("default", "runtime"), ("develop", "dev")):
        for name, item in (data.get(section) or {}).items():
            spec = str((item or {}).get("version", ""))
            deps.append(_dep("pypi", name, spec, scope, source, pinned=bool(spec), version=spec.lstrip("="),
                             markers=(item or {}).get("markers")))
    return deps, {}


def _parse_toml_lock(text: str, source: str, eco: str) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    data, deps = _toml(text), []
    for pkg in data.get("package") or []:
        if eco == "cargo" and not pkg.get("source"):
            continue  # a workspace member, not a dependency
        groups = pkg.get("groups") or [pkg.get("category", "main")]
        scope = "optional" if pkg.get("optional") else "runtime" if "main" in groups else "dev"
        deps.append(_dep(eco, pkg.get("name", ""), pkg.get("version", ""), scope, source, pinned=True,
                         version=pkg.get("version")))
    return deps, {}


_NPM_SECTIONS = (("dependencies", "runtime"), ("devDependencies", "dev"), ("peerDependencies", "peer"),
                 ("optionalDependencies", "optional"))


def _npm_dep(name: str, spec: str, scope: str, source: str) -> Dict[str, Any]:
    spec = str(spec)
    real, kind = name, ""
    if spec.startswith("npm:"):
        real, _, rng = spec[4:].rpartition("@")
        real, kind = real or rng, "alias"
    elif re.match(r"^(git\+|git:|github:|gitlab:|bitbucket:)|^[\w.-]+/[\w.-]+(#.*)?$", spec):
        kind = "git"
    elif spec.startswith(("http://", "https://")):
        kind = "url"
    elif spec.startswith(("file:", "link:", "workspace:", "portal:")):
        kind = "local"
    return _dep("npm", real, spec, scope, source, kind=kind, alias=name if real != name else None)


def _parse_package_json(text: str, source: str) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    data = _json(text)
    if not isinstance(data, dict):
        raise ToolError("package.json must be a JSON object.")
    deps = [_npm_dep(name, spec, scope, source) for section, scope in _NPM_SECTIONS
            for name, spec in (data.get(section) or {}).items() if isinstance(data.get(section), dict)]
    info: Dict[str, Any] = {}
    if data.get("name"):
        info["project"] = f"{data['name']} {data.get('version', '')}".strip()
    for key in ("engines", "workspaces", "packageManager"):
        if data.get(key):
            info[key] = data[key]
    for key in ("overrides", "resolutions"):
        if isinstance(data.get(key), dict):
            info[key] = len(data[key])
    return deps, info


def _parse_package_lock(text: str, source: str) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    data, deps = _json(text), []
    packages = data.get("packages") if isinstance(data, dict) else None
    info = {"lockfile_version": data.get("lockfileVersion")} if isinstance(data, dict) else {}
    if isinstance(packages, dict) and packages:
        root = packages.get("") or {}
        direct = {n for section, _ in _NPM_SECTIONS for n in (root.get(section) or {})}
        for key, meta in packages.items():
            if "node_modules/" not in key or not isinstance(meta, dict) or meta.get("link"):
                continue
            name = meta.get("name") or key.rsplit("node_modules/", 1)[-1]
            scope = ("dev" if meta.get("dev") or meta.get("devOptional") else "optional" if meta.get("optional")
                     else "peer" if meta.get("peer") else "runtime")
            deps.append(_dep("npm", name, meta.get("version", ""), scope, source, pinned=bool(meta.get("version")),
                             version=meta.get("version"), direct=key == f"node_modules/{name}" and name in direct))
        return deps, info

    def walk(tree: Dict[str, Any], depth: int) -> None:  # lockfileVersion 1
        for name, meta in (tree or {}).items():
            if isinstance(meta, dict) and len(deps) < 20000:
                scope = "dev" if meta.get("dev") else "optional" if meta.get("optional") else "runtime"
                deps.append(_dep("npm", name, meta.get("version", ""), scope, source, pinned=True,
                                 version=meta.get("version"), direct=depth == 0))
                if depth < 30:
                    walk(meta.get("dependencies") or {}, depth + 1)

    walk((data or {}).get("dependencies") or {}, 0)
    return deps, info


def _parse_yarn_lock(text: str, source: str) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    deps = []
    for block in re.split(r"\n(?=\S)", text):
        header = block.split("\n", 1)[0].strip()
        if not header.endswith(":") or header.startswith(("#", "__metadata")):
            continue
        specs = [s.strip().strip('"') for s in header[:-1].split(",") if s.strip()]
        if not specs or "@" not in specs[0][1:]:
            continue
        name = specs[0].rsplit("@", 1)[0] if not specs[0].startswith("@") else "@" + specs[0][1:].rsplit("@", 1)[0]
        m = re.search(r'^\s+version:?\s+"?([^"\s]+)"?', block, re.M)
        version = m.group(1) if m else ""
        deps.append(_dep("npm", name, ", ".join(s[len(name) + 1:] for s in specs), "runtime", source,
                         pinned=bool(version), version=version))
    return deps, {"note": "yarn.lock does not record dev/runtime scope; read package.json for that."}


def _parse_go_mod(text: str, source: str) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    deps, info, replaces, block = [], {}, [], ""
    for raw in text.splitlines():
        line, _, comment = raw.partition("//")
        line = line.strip()
        if not line:
            continue
        m = re.match(r"^(module|go|toolchain)\s+(\S+)", line)
        if m:
            info[m.group(1)] = m.group(2)
            continue
        m = re.match(r"^(require|replace|exclude|retract|tool|godebug)\s*\($", line)
        if m:
            block = m.group(1)
            continue
        if line == ")":
            block = ""
            continue
        m = re.match(r"^(require|replace|exclude|tool)\s+(.+)$", line)
        directive, body = (m.group(1), m.group(2)) if m else (block, line)
        if directive == "require":
            parts = body.split()
            if len(parts) >= 2:
                deps.append(_dep("go", parts[0].strip('"'), parts[1], "runtime", source, pinned=True,
                                 version=parts[1], direct="indirect" not in comment))
        elif directive == "replace":
            replaces.append(clip(body, 150))
        elif directive == "tool":
            info.setdefault("tools", []).append(body.strip())
    if replaces:
        info["replace"] = replaces[:10]
    return deps, info


def _parse_cargo_toml(text: str, source: str) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    data, deps = _toml(text), []
    pkg = data.get("package") or {}

    def take(table: Any, scope: str, target: str = "") -> None:
        for key, value in (table or {}).items() if isinstance(table, dict) else []:
            opts = value if isinstance(value, dict) else {"version": value}
            spec = str(opts.get("version", "") or ("workspace" if opts.get("workspace") else ""))
            name = opts.get("package") or key
            deps.append(_dep("cargo", name, spec, "optional" if opts.get("optional") else scope, source,
                             pinned=_pinned("cargo", spec) or bool(opts.get("rev")), alias=key if name != key else None,
                             url=opts.get("git") or opts.get("path"), target=target))

    sections = (("dependencies", "runtime"), ("dev-dependencies", "dev"), ("dev_dependencies", "dev"),
                ("build-dependencies", "build"), ("build_dependencies", "build"))
    for key, scope in sections:
        take(data.get(key), scope)
    for cfg, table in (data.get("target") or {}).items():
        for key, scope in sections:
            take((table or {}).get(key), scope, cfg)
    take((data.get("workspace") or {}).get("dependencies"), "runtime", "workspace")
    info = {"project": f"{pkg.get('name')} {pkg.get('version', '')}".strip()} if pkg.get("name") else {}
    info["note"] = "Cargo version '1.2' means '^1.2' (unpinned); only '=1.2.3' is pinned."
    return deps, info


def _strip_ruby_comment(line: str) -> str:
    quote_char = ""
    for i, ch in enumerate(line):
        if quote_char:
            quote_char = "" if ch == quote_char else quote_char
        elif ch in "'\"":
            quote_char = ch
        elif ch == "#":
            return line[:i]
    return line


_RUBY_KV = re.compile(r"""(?::(\w+)\s*=>|\b(\w+):)\s*(\[[^\]]*\]|:\w+|'[^']*'|"[^"]*"|[\w.]+)""")
_DEV_GROUPS = {"development", "dev", "test", "tests", "ci", "lint", "rubocop"}


def _parse_gemfile(text: str, source: str) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    deps, info, stack = [], {}, []
    for raw in text.splitlines():
        s = _strip_ruby_comment(raw).strip()
        if not s:
            continue
        m = re.match(r"^group\s+(.+?)\s+do\b", s)
        if m:
            stack.append(([a or b for a, b in re.findall(r":(\w+)|['\"](\w+)['\"]", m.group(1))],
                          "optional: true" in m.group(1) or ":optional => true" in m.group(1)))
            continue
        if re.search(r"\bdo\b(\s*\|[^|]*\|)?$", s) or re.match(r"^(if|unless|case|begin|while|until)\b", s):
            stack.append(([], False))
            continue
        if s == "end" or s.startswith("end "):
            if stack:
                stack.pop()
            continue
        m = re.match(r"""^gem\s*\(?\s*(['"])([^'"]+)\1(.*)$""", s)
        if m:
            rest = m.group(3)
            first = _RUBY_KV.search(rest)
            versions = [v for _, v in re.findall(r"""(['"])([^'"]*)\1""", rest[:first.start()] if first else rest)]
            opts = {(a or b): v for a, b, v in _RUBY_KV.findall(rest)}
            groups = [g for grp, _ in stack for g in grp]
            for key in ("group", "groups"):
                groups += re.findall(r"\w+", opts.get(key, ""))
            optional = any(opt for _, opt in stack)
            scope = "optional" if optional else "dev" if groups and set(groups) <= _DEV_GROUPS | {"default"} \
                and set(groups) & _DEV_GROUPS else "runtime"
            url = next((opts[k].strip("'\":") for k in ("git", "github", "path") if k in opts), "")
            deps.append(_dep("rubygems", m.group(2), ", ".join(versions), scope, source, group=",".join(groups),
                             url=url))
            continue
        m = re.match(r"""^ruby\s+['"]([^'"]+)""", s)
        if m:
            info["ruby"] = m.group(1)
        elif s.startswith("gemspec"):
            info["gemspec"] = "Dependencies declared in the .gemspec are not read."
    return deps, info


def _parse_composer(text: str, source: str) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    data, deps, platform = _json(text), [], []
    for section, scope in (("require", "runtime"), ("require-dev", "dev")):
        for name, spec in (data.get(section) or {}).items():
            if name == "php" or name.startswith(("ext-", "lib-")) or name.startswith("composer"):
                platform.append(f"{name} {spec}")
            else:
                deps.append(_dep("packagist", name, spec, scope, source))
    info: Dict[str, Any] = {"platform": platform} if platform else {}
    if data.get("name"):
        info["project"] = data["name"]
    return deps, info


def _parse_composer_lock(text: str, source: str) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    data = _json(text)
    return [_dep("packagist", p.get("name", ""), p.get("version", ""), scope, source, pinned=True,
                 version=p.get("version")) for key, scope in (("packages", "runtime"), ("packages-dev", "dev"))
            for p in data.get(key) or [] if isinstance(p, dict)], {}


_MAVEN_SCOPES = {"compile": "runtime", "runtime": "runtime", "system": "runtime", "provided": "build", "test": "dev"}


def _parse_pom(text: str, source: str) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    if re.search(r"<!(DOCTYPE|ENTITY)", text, re.I):
        raise ToolError("pom.xml files with DOCTYPE or ENTITY declarations are not parsed (entity expansion risk).")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise ToolError(f"Invalid XML: {exc}") from None
    for el in root.iter():
        if isinstance(el.tag, str) and "}" in el.tag:
            el.tag = el.tag.split("}", 1)[1]
    parent = root.find("parent")
    props: Dict[str, str] = {}
    for key in ("groupId", "artifactId", "version"):
        value = root.findtext(key) or (parent.findtext(key) if parent is not None else None) or ""
        props[f"project.{key}"] = props[f"pom.{key}"] = value.strip()
        if parent is not None and parent.findtext(key):
            props[f"project.parent.{key}"] = parent.findtext(key, "").strip()
    for child in root.find("properties") if root.find("properties") is not None else []:
        if isinstance(child.tag, str):
            props[child.tag] = (child.text or "").strip()

    def subst(value: str) -> str:
        for _ in range(5):
            new = re.sub(r"\$\{([^}]+)\}", lambda m: props.get(m.group(1), m.group(0)), value)
            if new == value:
                break
            value = new
        return value

    managed, boms = {}, []
    for dep in root.findall("dependencyManagement/dependencies/dependency"):
        key = f"{subst(dep.findtext('groupId', ''))}:{subst(dep.findtext('artifactId', ''))}"
        if dep.findtext("scope", "") == "import":
            boms.append(f"{key}:{subst(dep.findtext('version', ''))}")
        managed[key] = subst(dep.findtext("version", "").strip())
    deps = []
    groups = [("", root)] + [(p.findtext("id", "profile"), p) for p in root.findall("profiles/profile")]
    for profile, node in groups:
        for dep in node.findall("dependencies/dependency"):
            g, a = subst(dep.findtext("groupId", "").strip()), subst(dep.findtext("artifactId", "").strip())
            version, note = subst(dep.findtext("version", "").strip()), ""
            if not version and managed.get(f"{g}:{a}"):
                version, note = managed[f"{g}:{a}"], "version from dependencyManagement"
            unresolved = not version or "${" in version
            if unresolved:
                note = "version comes from a parent POM or BOM" if not version else "unresolved property"
            native = dep.findtext("scope", "compile").strip() or "compile"
            scope = "optional" if dep.findtext("optional", "").strip() == "true" else _MAVEN_SCOPES.get(native, "runtime")
            deps.append(_dep("maven", f"{g}:{a}", version, scope, source, pinned=not unresolved and _pinned("maven", version),
                             native_scope=native, unresolved=unresolved, note=note, profile=profile))
        for plugin in node.findall("build/plugins/plugin"):
            g = subst(plugin.findtext("groupId", "org.apache.maven.plugins").strip())
            version = subst(plugin.findtext("version", "").strip())
            deps.append(_dep("maven", f"{g}:{subst(plugin.findtext('artifactId', '').strip())}", version, "build",
                             source, native_scope="plugin", unresolved=not version or "${" in version, profile=profile))
    info: Dict[str, Any] = {"project": ":".join(props.get(f"project.{k}", "") for k in ("groupId", "artifactId", "version"))}
    if parent is not None:
        info["parent"] = ":".join(parent.findtext(k, "").strip() for k in ("groupId", "artifactId", "version"))
    if boms:
        info["boms"] = boms[:10]
    return deps, info


_GRADLE_CONF = (r"(?:implementation|api|compile|runtime|runtimeOnly|compileOnly|compileOnlyApi|annotationProcessor|"
                r"kapt|ksp|classpath|developmentOnly|coreLibraryDesugaring|lintChecks|detektPlugins|"
                r"[a-z]\w*(?:Implementation|Api|CompileOnly|RuntimeOnly|AnnotationProcessor|Compile|Runtime))")
_G_PRE = r"(?<![\w.$])(" + _GRADLE_CONF + r")\s*\(?\s*"
_GRADLE_STR = re.compile(_G_PRE + r"(?:(?:platform|enforcedPlatform)\s*\(\s*)?([\"'])([^\"'\n]+?)\2")
_GRADLE_MAP = re.compile(_G_PRE + r"group\s*[:=]\s*[\"']([^\"']+)[\"']\s*,\s*name\s*[:=]\s*[\"']([^\"']+)[\"']"
                         r"(?:\s*,\s*version\s*[:=]\s*[\"']([^\"']+)[\"'])?")
_GRADLE_KOTLIN = re.compile(_G_PRE + r"kotlin\(\s*\"([\w-]+)\"(?:\s*,\s*\"([^\"]+)\")?\s*\)")
_GRADLE_CATALOG = re.compile(_G_PRE + r"(?:(?:platform|enforcedPlatform)\s*\(\s*)?(libs\.[\w.]+)")
_GRADLE_PROJECT = re.compile(_G_PRE + r"project\s*\(\s*(?:path\s*[:=]\s*)?[\"']([^\"']+)[\"']")


def _gradle_scope(conf: str) -> str:
    c = conf.lower()
    if "test" in c or c in ("developmentonly", "debugimplementation"):
        return "dev"
    if c.endswith(("compileonly", "compileonlyapi", "annotationprocessor")) or c in (
            "kapt", "ksp", "classpath", "corelibrarydesugaring", "lintchecks", "detektplugins"):
        return "build"
    return "runtime"


def _parse_gradle(text: str, source: str) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    text = re.sub(r'("(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\')|//[^\n]*|/\*.*?\*/',
                  lambda m: m.group(1) or "", text, flags=re.S)
    variables: Dict[str, str] = {}
    for m in re.finditer(r"""(?:\b(?:def|val|var|String)\s+|\bext\.|\bextra\[\s*["'])?\b(\w+)["']?\s*\]?\s*=\s*["']([^"'$\n]{1,80})["']""", text):
        variables[m.group(1)] = m.group(2)
    for m in re.finditer(r"""set\(\s*["'](\w+)["']\s*,\s*["']([^"'$\n]+)["']\s*\)|val\s+(\w+)\s+by\s+extra\(\s*"([^"]+)"\s*\)""", text):
        variables[m.group(1) or m.group(3)] = m.group(2) or m.group(4)
    for m in re.finditer(r"(\w+)\s*=\s*\[([^\]]{0,5000})\]", text):
        for k, v in re.findall(r"""['"]?(\w+)['"]?\s*:\s*['"]([^'"$\n]+)['"]""", m.group(2)):
            variables[f"{m.group(1)}.{k}"] = variables.setdefault(k, v)

    def resolve(value: str) -> str:
        value = re.sub(r"\$\{([\w.]+?)\}", lambda m: variables.get(m.group(1), variables.get(
            m.group(1).split(".")[-1], m.group(0))), value)
        return re.sub(r"\$(\w+)", lambda m: variables.get(m.group(1), m.group(0)), value)

    deps, spans, local = [], [], []

    def add(start: int, conf: str, group: str, name: str, version: str, **extra: Any) -> None:
        spans.append(start)
        version = resolve(version or "")
        unresolved = not version or "$" in version
        deps.append(_dep("maven", f"{resolve(group)}:{resolve(name)}", version, _gradle_scope(conf), source,
                         pinned=not unresolved and _pinned("maven", version) and "latest." not in version,
                         native_scope=conf, unresolved=unresolved, **extra))

    for m in _GRADLE_STR.finditer(text):
        coord = m.group(3).split("@")[0]
        parts = coord.split(":")
        if len(parts) >= 2 and re.fullmatch(r"[\w.\-${}]+", parts[0]) and parts[1]:
            add(m.start(), m.group(1), parts[0], parts[1], parts[2] if len(parts) > 2 else "",
                classifier=parts[3] if len(parts) > 3 else None, platform="platform(" in m.group(0).lower() or None)
    for m in _GRADLE_MAP.finditer(text):
        add(m.start(), m.group(1), m.group(2), m.group(3), m.group(4) or "")
    for m in _GRADLE_KOTLIN.finditer(text):
        add(m.start(), m.group(1), "org.jetbrains.kotlin", f"kotlin-{m.group(2)}", m.group(3) or "")
    for m in _GRADLE_CATALOG.finditer(text):
        alias = re.sub(r"\.get$", "", m.group(2))
        spans.append(m.start())
        deps.append(_dep("maven", alias, "", _gradle_scope(m.group(1)), source, pinned=False, native_scope=m.group(1),
                         unresolved=True, note="version catalog alias (see gradle/libs.versions.toml)"))
    local = [m.group(2) for m in _GRADLE_PROJECT.finditer(text)]
    for m in re.finditer(r"""\bid\s*\(?\s*["']([\w.-]+)["']\s*\)?\s*version\s*\(?\s*["']([^"']+)["']|"""
                         r"""\bkotlin\(\s*"([\w.-]+)"\s*\)\s*version\s*"([^"]+)\"""", text):
        plugin = m.group(1) or f"org.jetbrains.kotlin.{m.group(3)}"
        deps.append(_dep("gradle-plugin", plugin, resolve(m.group(2) or m.group(4)), "build", source,
                         native_scope="plugins"))
    info: Dict[str, Any] = {"project_dependencies": local[:20]} if local else {}
    if re.search(r"\b(files|fileTree)\s*\(", text):
        info["note"] = "Local jar files (files/fileTree) are not listed."
    return deps, info


def _parse_catalog(text: str, source: str) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    data, deps = _toml(text), []
    versions = {k: (v if isinstance(v, str) else (v or {}).get("strictly") or (v or {}).get("require") or
                    (v or {}).get("prefer") or "") for k, v in (data.get("versions") or {}).items()}
    for alias, value in (data.get("libraries") or {}).items():
        if isinstance(value, str):
            parts = value.split(":")
            module, version = ":".join(parts[:2]), parts[2] if len(parts) > 2 else ""
        else:
            module = value.get("module") or f"{value.get('group', '')}:{value.get('name', '')}"
            ver = value.get("version")
            version = versions.get(value.get("version.ref") or (ver or {}).get("ref", "") if isinstance(ver, dict)
                                   else "", "") if not isinstance(ver, str) else ver
            if isinstance(value.get("version"), dict) and "ref" in value["version"]:
                version = versions.get(value["version"]["ref"], "")
        deps.append(_dep("maven", module, version, "runtime", source, alias=alias, unresolved=not version))
    return deps, {"note": "A version catalog declares versions; scope depends on how build files use each alias."}


_PARSERS: Dict[str, Tuple[Any, str, bool]] = {
    "requirements.txt": (_parse_requirements, "pypi", False), "pyproject.toml": (_parse_pyproject, "pypi", False),
    "Pipfile": (_parse_pipfile, "pypi", False), "Pipfile.lock": (_parse_pipfile_lock, "pypi", True),
    "poetry.lock": (lambda t, s: _parse_toml_lock(t, s, "pypi"), "pypi", True),
    "package.json": (_parse_package_json, "npm", False), "package-lock.json": (_parse_package_lock, "npm", True),
    "yarn.lock": (_parse_yarn_lock, "npm", True), "go.mod": (_parse_go_mod, "go", False),
    "Cargo.toml": (_parse_cargo_toml, "cargo", False),
    "Cargo.lock": (lambda t, s: _parse_toml_lock(t, s, "cargo"), "cargo", True),
    "Gemfile": (_parse_gemfile, "rubygems", False), "composer.json": (_parse_composer, "packagist", False),
    "composer.lock": (_parse_composer_lock, "packagist", True), "pom.xml": (_parse_pom, "maven", False),
    "build.gradle": (_parse_gradle, "maven", False), "build.gradle.kts": (_parse_gradle, "maven", False),
    "libs.versions.toml": (_parse_catalog, "maven", False),
}
_NAMES = {k.lower(): k for k in _PARSERS} | {"npm-shrinkwrap.json": "package-lock.json", "gems.rb": "Gemfile"}


def _format_from_name(filename: str) -> str:
    low = filename.replace("\\", "/").rsplit("/", 1)[-1].strip().lower()
    if low in _NAMES:
        return _NAMES[low]
    for suffix, fmt in ((".pom", "pom.xml"), (".gradle.kts", "build.gradle.kts"), (".gradle", "build.gradle"),
                        (".versions.toml", "libs.versions.toml"), (".txt", "requirements.txt"),
                        (".in", "requirements.txt"), (".pip", "requirements.txt")):
        if low.endswith(suffix):
            return fmt
    return ""


def _detect_format(text: str) -> str:
    head = text.lstrip()[:200000]
    if head.startswith(("{", "[")):
        try:
            data = json.loads(head) if len(head) < 200000 else {}
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            return ""
        if "lockfileVersion" in data:
            return "package-lock.json"
        if "_meta" in data and ("default" in data or "develop" in data):
            return "Pipfile.lock"
        if "content-hash" in data and "packages" in data:
            return "composer.lock"
        if "require" in data or "require-dev" in data:
            return "composer.json"
        return "package.json"
    if head.startswith("<") and "<project" in head:
        return "pom.xml"
    if "# yarn lockfile" in head or ("__metadata:" in head and "resolution:" in head):
        return "yarn.lock"
    if re.search(r"^module\s+\S+", head, re.M) and re.search(r"^(go\s+\d|require\b)", head, re.M):
        return "go.mod"
    if "[[package]]" in head:
        return "Cargo.lock" if re.search(r'source = "(registry|git)\+', head) or "checksum =" in head else "poetry.lock"
    if re.search(r"^\[(project|tool\.poetry|build-system|dependency-groups)", head, re.M):
        return "pyproject.toml"
    if re.search(r"^\[(package|workspace)\]", head, re.M) and "dependencies" in head:
        return "Cargo.toml"
    if re.search(r"^\[(packages|dev-packages)\]", head, re.M):
        return "Pipfile"
    if re.search(r"^\[(libraries|versions)\]", head, re.M):
        return "libs.versions.toml"
    if re.search(r"""^\s*gem\s+['"]""", head, re.M):
        return "Gemfile"
    if re.search(r"\bdependencies\s*\{", head):
        return "build.gradle.kts" if re.search(r"\b\w+\(\s*\"[^\"]+:[^\"]+\"\s*\)", head) else "build.gradle"
    if re.search(r"^[A-Za-z0-9][\w.\-]*\s*(\[[^\]]*\])?\s*([<>=!~]=?|@|;|$)", head, re.M):
        return "requirements.txt"
    return ""


def _norm_name(eco: str, name: str) -> str:
    if eco == "pypi":
        return re.sub(r"[-_.]+", "-", name).lower()
    return name.lower().replace("_", "-") if eco == "cargo" else name.lower() if eco in ("npm", "packagist",
                                                                                         "rubygems") else name


def _duplicates(deps: List[Dict[str, Any]], lock_sources: set) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for d in deps:
        groups.setdefault((d["ecosystem"], _norm_name(d["ecosystem"], d["name"])), []).append(d)
    dups, multi = [], []
    for (eco, _name), recs in groups.items():
        if len(recs) < 2:
            continue
        declared = [r for r in recs if r["source"] not in lock_sources]
        locked = [r for r in recs if r["source"] in lock_sources]
        versions = sorted({r.get("version") or r["spec"] for r in locked})
        if len(versions) > 1:
            multi.append({"name": recs[0]["name"], "ecosystem": eco, "versions": versions[:8]})
        if len(declared) < 2:
            continue
        variants = {(r["spec"], r.get("markers", "")) for r in declared}
        specs = sorted({r["spec"] for r in declared if r["spec"]})
        if len({r.get("markers", "") for r in declared}) == len(declared) and len(declared) == len(variants):
            continue  # one entry per environment marker: intended
        dups.append({"name": recs[0]["name"], "ecosystem": eco, "kind": "conflicting specs" if len(specs) > 1 else
                     "duplicate", "specs": specs or [""], "scopes": sorted({r["scope"] for r in declared}),
                     "sources": sorted({r["source"] for r in declared})})
    return dups[:30], multi[:20]


def _pi_query(deps: List[Dict[str, Any]]) -> str:
    chosen, seen = [], set()
    ordered = sorted(deps, key=lambda d: (not d["pinned"], d["scope"] != "runtime", not d.get("direct", True)))
    for d in ordered:
        if d["ecosystem"] not in _PI_ECOSYSTEMS or d["name"] in seen or d.get("unresolved") or d.get("kind"):
            continue
        version = d.get("version") or (re.sub(r"^[=v]+", "", d["spec"].lstrip("=")) if d["pinned"] else "")
        seen.add(d["name"])
        if d["ecosystem"] == "pypi":
            chosen.append(f"pypi:{d['name']}" + (f"=={version}" if version else ""))
        elif d["ecosystem"] == "maven":
            chosen.append(f"maven:{d['name']}" + (f":{version}" if version else ""))
        else:
            chosen.append(f"{d['ecosystem']}:{d['name']}" + (f"@{version}" if version else ""))
        if len(chosen) == 10:
            break
    return ", ".join(chosen)


def _file_inputs(content: Any, filename: str, files: Any) -> List[Tuple[str, str]]:
    inputs: List[Tuple[str, str]] = []
    if isinstance(files, str) and files.strip()[:1] in "[{":
        try:
            files = json.loads(files)
        except ValueError:
            files = None
    if isinstance(files, dict):
        inputs += [(str(k), str(v)) for k, v in files.items() if v]
    elif isinstance(files, list):
        for item in files:
            if isinstance(item, dict):
                text = item.get("content") or item.get("text") or ""
                if text:
                    inputs.append((str(item.get("filename") or item.get("name") or item.get("path") or ""), str(text)))
    if content and str(content).strip():
        inputs.append((str(filename or ""), str(content)))
    return inputs


class Manifest_Parser_Tool(BaseTool):
    tool_category = "Packages"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Manifest_Parser_Tool",
            tool_description=(
                "Parses dependency manifests offline into one normalized list (ecosystem, name, version spec, "
                "pinned, scope runtime/dev/optional/peer/build, source file) and reports duplicate or conflicting "
                "specs and unpinned dependencies. Reads requirements.txt, pyproject.toml (PEP 621, Poetry, "
                "dependency groups), Pipfile(.lock), poetry.lock, package.json, package-lock.json, yarn.lock, go.mod, "
                "Cargo.toml/.lock, Gemfile, composer.json/.lock, pom.xml and build.gradle(.kts). Its output feeds "
                "Package_Intelligence_Tool, which checks versions and vulnerabilities."),
            tool_version="1.0.0",
            input_types={
                "content": "str - The manifest text.",
                "filename": "str - Its file name, e.g. 'requirements-dev.txt' or 'pom.xml' (optional: the format "
                            "is detected from the content otherwise; the name also hints scope for requirements).",
                "files": "dict | list - Several manifests at once: {'package.json': '...', 'go.mod': '...'} or "
                         "[{'filename': ..., 'content': ...}] (at most 20).",
                "scope": "str - Only list dependencies of this scope: runtime, dev, optional, peer or build.",
                "direct_only": "bool - Skip transitive entries of lock files and go.mod '// indirect' (default False).",
                "offset": "int - Skip this many listed dependencies (paging; default 0).",
                "limit": "int - Maximum dependencies listed (default 100, at most 500).",
            },
            output_type=("dict - {'files': [{source_file, format, ecosystem, dependencies, ...}], 'summary': {total, "
                         "unpinned, unresolved_versions, by_scope, by_ecosystem}, 'dependencies': [{ecosystem, name, "
                         "spec, pinned, scope, source, ...}], 'duplicates', 'unpinned_names', "
                         "'package_intelligence_query', 'next_offset'}; {'error': ...} on failure."),
            demo_commands=[
                {"command": 'execution = tool.execute(content="flask>=2.0\\nrequests==2.31.0\\n-r base.txt\\n", '
                            'filename="requirements.txt")', "description": "Parse a requirements file."},
                {"command": 'execution = tool.execute(files={"package.json": "{\\"dependencies\\": {\\"react\\": '
                            '\\"^18.2.0\\"}, \\"devDependencies\\": {\\"jest\\": \\"29.7.0\\"}}", "go.mod": '
                            '"module x\\ngo 1.22\\nrequire github.com/gin-gonic/gin v1.9.1\\n"})',
                 "description": "Parse two manifests at once."},
                {"command": 'execution = tool.execute(content=pom_xml_text, filename="pom.xml", scope="runtime")',
                 "description": "Runtime dependencies of a Maven project with ${properties} resolved."},
            ],
            user_metadata={
                "limitation": "Reads only the given text: included files (-r), parent POMs, BOMs, gradle.properties "
                              "and version catalogs referenced from build files are not fetched (versions from them "
                              "show as unresolved). Gradle files are matched with patterns for common notations, "
                              "not evaluated. TOML needs Python 3.11+.",
                "best_practice": "Pass the file name for reliable detection. Then call Package_Intelligence_Tool "
                                 "with packages=<package_intelligence_query> (or its manifest input) for latest "
                                 "versions and vulnerabilities, and License_Info_Tool for license checks.",
            },
        )

    def execute(self, content: str = "", filename: str = "", files: Any = None, scope: str = "",
                direct_only: Any = False, offset: Any = 0, limit: Any = 100) -> Dict[str, Any]:
        inputs = _file_inputs(content, filename, files)
        if not inputs:
            return error_result("Give the manifest text in `content` (and its `filename`), or several in `files`.")
        if len(inputs) > 20 or sum(len(t) for _, t in inputs) > 8_000_000:
            return error_result("Too much input: at most 20 files and 8 MB in total.")
        offset, limit = _as_int(offset, 0, 0, 10**6), _as_int(limit, 100, 1, 500)
        scope = (scope or "").strip().lower()
        if scope and scope not in ("runtime", "dev", "optional", "peer", "build"):
            return error_result("scope must be runtime, dev, optional, peer or build.")
        all_deps, infos, errors, lock_sources = [], [], [], set()
        for name, text in inputs:
            fmt = _format_from_name(name) or _detect_format(text)
            source = name.replace("\\", "/").rsplit("/", 1)[-1] if name else fmt or "input"
            if not fmt:
                errors.append({"source": source, "error": "Unknown manifest format; give `filename`."})
                continue
            parser, eco, is_lock = _PARSERS[fmt]
            try:
                deps, info = parser(text, source)
            except ToolError as exc:
                errors.append({"source": source, "format": fmt, "error": str(exc)})
                continue
            except (ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError) as exc:
                errors.append({"source": source, "format": fmt, "error": f"Could not parse: {type(exc).__name__}"})
                continue
            if is_lock:
                lock_sources.add(source)
            infos.append({"source_file": source, "format": fmt, "ecosystem": eco, "dependencies": len(deps),
                          **{k: v for k, v in info.items() if v}})
            all_deps.extend(deps)
        if not infos:
            return error_result(errors[0]["error"], errors=errors)
        dups, multi = _duplicates(all_deps, lock_sources)
        wanted = [d for d in all_deps if (not scope or d["scope"] == scope)
                  and (not _as_bool(direct_only) or d.get("direct", True))]
        listed, size = [], 0
        for rec in wanted[offset:offset + limit]:
            cost = len(json.dumps(rec, default=str))
            if listed and size + cost > 5500:
                break
            listed.append(rec)
            size += cost
        unpinned = [d for d in all_deps if not d["pinned"] and not d.get("unresolved")]
        result: Dict[str, Any] = {
            "files": infos,
            "summary": {"total": len(all_deps), "matching": len(wanted), "listed": len(listed),
                        "unpinned": len(unpinned), "unresolved_versions": sum(1 for d in all_deps if d.get("unresolved")),
                        "by_scope": dict(Counter(d["scope"] for d in all_deps)),
                        "by_ecosystem": dict(Counter(d["ecosystem"] for d in all_deps))},
            "dependencies": listed,
            "duplicates": dups,
            "unpinned_names": sorted({d["name"] for d in unpinned})[:40],
            "package_intelligence_query": _pi_query(all_deps),
            "next_step": "Pass package_intelligence_query to Package_Intelligence_Tool(packages=...) for latest "
                         "versions and known vulnerabilities.",
        }
        if offset + len(listed) < len(wanted):
            result["next_offset"] = offset + len(listed)
        if multi:
            result["multiple_versions"] = multi
        if errors:
            result["errors"] = errors
        return result
