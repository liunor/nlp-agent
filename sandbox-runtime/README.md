# CPU classroom runtime

The runtime installs its classroom dependencies at image build time. It does
not grant sandbox code network access or permission to change system packages.

| Use | Packages |
| --- | --- |
| Arrays and scientific computing | NumPy, SciPy, SymPy |
| Tables, CSV, Excel | Pandas, openpyxl |
| Machine learning and text features | scikit-learn |
| Plotting and images | Matplotlib, Seaborn, Pillow, Noto CJK fonts |
| Chinese text processing | jieba, regex |
| CPU neural networks and NLP | PyTorch, Transformers, tokenizers, SentencePiece, safetensors |
| Graphs and utilities | NetworkX, tqdm, PyYAML |
| Interactive execution | ipykernel |

`requirements.in` declares the supported package families. `requirements.lock`
pins the Linux/Python 3.11 resolution, including transitive dependencies and
download hashes. PyTorch remains pinned separately to its CPU-only wheel index.
Build runs `pip check` and a PyTorch/NumPy round trip. Refresh the lock with:

```powershell
uv pip compile sandbox-runtime/requirements.in --python-version 3.11 --python-platform x86_64-manylinux_2_28 --generate-hashes --output-file sandbox-runtime/requirements.lock
```

Matplotlib uses the headless Agg backend and Chinese-capable fonts. Save plots
under `/workspace/artifacts` for artifact delivery, or under `/files` when the
writable platform-files bridge is enabled. Caches go to writable `/tmp` paths.
BLAS/OpenMP default to one thread to fit the shared 2-core host.

Transformers supports local model configuration and local model/tokenizer files.
No pretrained weights or large corpora are bundled; `from_pretrained` must use
an available local path. Hub downloads are disabled. jieba includes its own
dictionary and can tokenize without a download.

CI runs `/opt/nova-runtime/verify_profile.py` in a hardened runsc container.
The acceptance covers CPU tensor/NumPy interoperability, CSV/Excel, a linear
system, TF-IDF, Chinese segmentation, Unicode regex, safe YAML, graph paths,
symbolic math, safetensors, a tiny randomly initialized BERT, and Chinese PNG
rendering. It performs no network or model downloads. Normal runtime health
probes check only PyTorch and NumPy interoperability; they do not import the
whole classroom suite into every idle kernel.

To inspect installed versions from sandbox code:

```python
from importlib.metadata import version
for name in ("numpy", "pandas", "scipy", "scikit-learn", "torch", "transformers"):
    print(name, version(name))
```

Existing containers keep their original installed packages until the Manager
replaces them. Deploy the rebuilt runtime digest and reset the runtime to use
the updated profile; merely refreshing the browser does not upgrade a container.

## Experimental resident Runner

Run these commands from the repository root on Linux/amd64 with BuildKit.
The Dockerfile-specific ignore list restricts the build context to the
adapter and its build inputs. The existing Kernel image remains separate.

```sh
docker build -f sandbox-runtime/Dockerfile.runner --target classroom-rootfs -t nova-classroom-rootfs:base .
docker run --rm --read-only --cap-drop ALL --security-opt no-new-privileges=true --network none nova-classroom-rootfs:base
docker build -f sandbox-runtime/Dockerfile.runner -t nova-classroom-runner:3.6 .
docker run --rm --read-only --cap-drop ALL --security-opt no-new-privileges=true --network none nova-classroom-runner:3.6
```

The build pins the Python base digest, NsJail 3.6 source commit and its Kafel
submodule archive checksums. Debian packages come from the configured repositories
and can change. Record the final image digest for each acceptance run.

The build compiles the generated NsJail configuration against its protobuf schema.
A non-root build step installs the candidate filter on a fixed Python process
and checks CSV handling, socket denial and fork denial. The separate rootfs smoke test checks
standard-library imports. The final image prints hashes and exits without opening
a listener. These checks do not execute a student task through NsJail.

The image also contains a private TLS service. On a provisioned Linux node,
use `python -B -m server.sandbox.runner_service --config /run/nova/runner.json`
with the paths, journal storage and task slots described in the
[service configuration](../docs/sandbox-phase5.md#private-runner-service).
The default image command remains a packaging check.

Only the single-process base profile is included. It omits third-party packages
and is unsuitable for plotting or machine-learning workloads. Use the
[Linux acceptance procedure](../docs/sandbox-phase5.md#experimental-nsjail-acceptance-test)
on an isolated node before considering any student access.
