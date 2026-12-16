# Third-party notices

## OctoTools (code, prompts, tool cards)

This project reimplements OctoTools (Lu et al., 2025). The agent prompts, the
structured-output schemas and most tool-card metadata follow the official
implementation at https://github.com/octotools/octotools, which is released
under the MIT License:

```
MIT License

Copyright (c) 2025 Pan Lu.

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

The example images in `data/images/` (`baseball.png`, `car.png`,
`english.png`) come from the same repository's tool examples. The copies in
`tooler/server/examples/` (used by the web app's example gallery) are the
same files.

## Benchmark data (`tooler/benchmarks/data/`)

`gameof24.json`, `medqa.json` and `mmlu-pro.json` are copied from the
OctoTools task files, which are released under the Creative Commons
Attribution 4.0 International License (CC BY 4.0,
https://creativecommons.org/licenses/by/4.0/). They are samples of:

- Game of 24 (Lile, 2024)
- MedQA (Jin et al., 2021)
- MMLU-Pro (Wang et al., 2024)

Please cite the original datasets and the OctoTools paper if you use them:

```bibtex
@article{lu2025octotools,
  title   = {OctoTools: An Agentic Framework with Extensible Tools for Complex Reasoning},
  author  = {Lu, Pan and Chen, Bowen and Liu, Sheng and Thapa, Rahul and Boen, Joseph and Zou, James},
  journal = {arXiv preprint arXiv:2502.11271},
  year    = {2025}
}
```
