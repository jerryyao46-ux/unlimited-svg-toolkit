# Notice

This project is a portable toolkit around Baidu's open-source
[Unlimited-SVG](https://github.com/baidu/Unlimited-SVG) project.

- Unlimited-SVG model and upstream code: Copyright (c) 2026 Baidu, MIT License.
- Upstream license: `LICENSE-Unlimited-SVG.txt`.
- The bundled palette registry is derived from the YZZ AI Tools design system.
- Model weights are not included in this repository or in the Windows executable.

## Bundled executable dependencies

- uv: Astral, MIT / Apache-2.0, https://github.com/astral-sh/uv (the packaged bootstrap binary is version 0.13.13).
- Pillow: HPND and bundled-library notices, https://github.com/python-pillow/Pillow.
- PyMuPDF / MuPDF: AGPL-3.0 (or a separate commercial license from its publisher), https://github.com/pymupdf/PyMuPDF and https://mupdf.com/.
- CPython: Python Software Foundation License, https://www.python.org/.
- Tcl/Tk: Tcl/Tk license, https://www.tcl.tk/.
- NumPy where collected by PyInstaller: BSD and bundled numerical-library licenses, https://numpy.org/.

The wrapper source is MIT; third-party code retains its original license. Distribution of a combined executable containing PyMuPDF is subject to its applicable AGPL terms. Corresponding wrapper source is published in this repository; upstream sources are linked above. Build-time dependency versions and bundled license texts are included with the portable ZIP distribution. Python/CUDA/model dependencies downloaded later are installed separately and retain their upstream notices.

## Download origins

The recommended source is Baidu's official Hugging Face model repository. The optional GitHub release mirror is maintained by `etiennescheid/Unlimited-SVG-Model`, not by Baidu. Mirror SHA256 checks validate transfer integrity; they are not an official endorsement. Clients connect to these platforms directly and do not use an author-hosted proxy or file server.
