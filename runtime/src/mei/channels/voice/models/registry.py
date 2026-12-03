"""Local voice model catalog and engine registry (decisions 0017, 0029).

Defines every downloadable voice model with its pinned SHA-256 digest and size, plus the static
engine registry mapping each voice pipeline stage (`denoise`, `vad`, `stt`, `tts`, `wake`,
`turn`, `cleanup`) to the models it requires. Imports no ML or engine code so both the core and
the jailed worker can inspect it freely.
"""

import os
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from mei.ops.runtime import data_dir
from mei.protocol import VoiceSettings

RELEASES = "https://github.com/k2-fsa/sherpa-onnx/releases/download"


@dataclass(frozen=True)
class Model:
    folder: str  # under the models directory; a file for single-file models
    part: str  # what it is, as people read it
    url: str
    sha256: str  # of the download: pinned, checked before anything is unpacked
    size: int  # bytes to download

    @property
    def archive(self) -> bool:
        return self.url.endswith(".tar.bz2")


def _release(tag: str, name: str, part: str, sha256: str, size: int) -> Model:
    folder = name.removesuffix(".tar.bz2")
    return Model(folder, part, f"{RELEASES}/{tag}/{name}", sha256, size)


# Pinned from k2-fsa's releases (the spike's downloads and the release API agree; the wake-word
# archive has no published digest, so its hash is the spike's).
SILERO = _release("asr-models", "silero_vad.onnx", "voice detection",
                  "9e2449e1087496d8d4caba907f23e0bd3f78d91fa552479bb9c23ac09cbb1fd6", 643_854)
KROKO = _release("asr-models", "sherpa-onnx-streaming-zipformer-en-kroko-2025-08-06.tar.bz2", "speech to text",
                 "c8676e5ff9ac2a85296e53ee0fd4d5fb1db6770e7a7647166eeafe349ade6834", 57_267_600)
PIPER = {"amy": _release("tts-models", "vits-piper-en_US-amy-low.tar.bz2", "voice: Amy",
                         "c70f5284a09a7fd4ed203b39b2ff51cac1432b422b852eb647b481dade3cf639", 67_095_344),
         "lessac": _release("tts-models", "vits-piper-en_US-lessac-medium.tar.bz2", "voice: Lessac",
                            "9e3febfacf0abf4270172d2958bcec246032b7e88efc2720840cc80c93de334e", 67_230_653)}
KOKORO = _release("tts-models", "kokoro-en-v0_19.tar.bz2", "natural voices",
                  "912804855a04745fa77a30be545b3f9a5d15c4d66db00b88cbcd4921df605ac7", 319_625_534)
KWS = _release("kws-models", "sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01.tar.bz2", "wake word",
               "f170013b4716e41b62b9bfd809687c207cef798ef9bc6534d524e17af9b6561a", 17_626_723)
# Noise suppression (decision 0029): checked against the release's checksum.txt.
GTCRN = _release("speech-enhancement-models", "gtcrn_simple.onnx", "noise suppression",
                 "e77603ac0c23dac3227dd2d7135b3a585cbee2679048aecfa886657d3ae1b534", 535_638)
CATALOG = {"silero": SILERO, "kroko": KROKO, "piper-amy": PIPER["amy"], "piper-lessac": PIPER["lessac"],
           "kokoro": KOKORO, "wake": KWS, "gtcrn": GTCRN}

# Kokoro v0.19's speakers, by speaker id.
KOKORO_VOICES = ("af", "af_bella", "af_nicole", "af_sarah", "af_sky", "am_adam", "am_michael", "bf_emma",
                 "bf_isabella", "bm_george", "bm_lewis")


def kokoro_label(voice: str) -> str:
    """"bf_emma" → "Emma (British, woman)"; plain "af" is Kokoro's default blend."""
    accent = {"a": "American", "b": "British"}.get(voice[:1], "")
    who = {"f": "woman", "m": "man"}.get(voice[1:2], "")
    name = voice[3:].capitalize() or "Default"
    return f"{name} ({accent}, {who})" if accent and who else name


def models_dir() -> Path:
    """MEI_VOICE_MODELS overrides it (tests and development point it at the spike's models)."""
    override = os.environ.get("MEI_VOICE_MODELS", "")
    return Path(override) if os.path.isabs(override) else data_dir() / "voice" / "models"


def have(model: Model, root: Path | None = None) -> bool:
    return ((root or models_dir()) / model.folder).exists()


# ── Engine registry ──────────────────────────────────────────────────────────

Part = Literal["denoise", "vad", "stt", "tts", "wake", "turn", "cleanup"]
Status = Literal["stable", "experimental", "archived"]
PARTS: tuple[Part, ...] = ("denoise", "vad", "stt", "tts", "wake", "turn", "cleanup")


def _none(_s: VoiceSettings) -> tuple[Model, ...]:
    return ()


@dataclass(frozen=True)
class Engine:
    id: str  # what settings keep (for speech to text on this computer, "local")
    part: Part
    label: str
    status: Status = "stable"
    cloud: bool = False  # runs in the core, with a provider's key; the worker only asks for it
    # Voice works without it until its models are downloaded (it is offered meanwhile).
    optional: bool = False
    # The downloaded models it runs from, for these settings (Piper's depend on the voice).
    needs: Callable[[VoiceSettings], tuple[Model, ...]] = field(default=_none)


def _piper(s: VoiceSettings) -> tuple[Model, ...]:
    return (PIPER.get(s.voice, PIPER["amy"]),)


ENGINES: tuple[Engine, ...] = (
    Engine("gtcrn", "denoise", "GTCRN noise suppression", optional=True, needs=lambda _s: (GTCRN,)),
    Engine("silero", "vad", "Silero", needs=lambda _s: (SILERO,)),
    Engine("local", "stt", "Kroko (on this computer)", needs=lambda _s: (KROKO,)),
    Engine("openai", "stt", "OpenAI", cloud=True),
    Engine("groq", "stt", "Groq", cloud=True),
    Engine("piper", "tts", "Piper", needs=_piper),
    Engine("kokoro", "tts", "Kokoro", needs=lambda _s: (KOKORO,)),
    Engine("openai", "tts", "OpenAI", cloud=True, needs=_piper),  # Piper speaks when the cloud can't
    Engine("gemini", "tts", "Gemini", cloud=True, needs=_piper),
    Engine("kws", "wake", "Keyword spotter", needs=lambda _s: (KWS,)),
    Engine("words", "turn", "By the last word"),
    Engine("rules", "cleanup", "Fillers and stutters"),
)


def engine(part: Part, engine_id: str) -> Engine:
    for e in ENGINES:
        if e.part == part and e.id == engine_id:
            return e
    raise KeyError(f"no {part} engine {engine_id!r}")


def offered(part: Part, experimental: bool = False) -> list[Engine]:
    """The engines a person may choose for `part`: stable ones, and experimental ones if they asked."""
    return [e for e in ENGINES if e.part == part and (e.status == "stable" or (experimental and e.status == "experimental"))]


def chosen(s: VoiceSettings) -> list[Engine]:
    """The engines these settings run. Kroko always runs: it shows what is heard live, even when a
    cloud provider writes the final text, and writes it when the cloud can't."""
    picks = [engine("denoise", "gtcrn"), engine("vad", "silero"), engine("stt", "local"), engine("tts", s.tts),
             engine("turn", "words"), engine("cleanup", "rules")]
    if s.stt != "local":
        picks.append(engine("stt", s.stt))
    if s.wake_word:
        picks.append(engine("wake", "kws"))
    return picks


def needed(s: VoiceSettings, required_only: bool = False) -> tuple[Model, ...]:
    """The local models these settings use, each once, in the registry's order (`required_only`:
    those voice can't start without)."""
    seen: dict[str, Model] = {}
    for e in chosen(s):
        if required_only and e.optional:
            continue
        for m in e.needs(s):
            seen.setdefault(m.folder, m)
    return tuple(seen.values())


def listing(experimental: bool = False) -> list[dict]:
    """For Settings: each part's engines that may be offered, with their status."""
    return [{"id": e.id, "part": e.part, "label": e.label, "status": e.status, "cloud": e.cloud}
            for part in PARTS for e in offered(part, experimental)]
