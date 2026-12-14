"""A song's tempo, key, time signature and lyrics language (ACE-Step 1.5 on ComfyUI 0.32)."""

import itertools

from aivo.catalog.loader import Catalog
from aivo.catalog.music import KEYSCALES, LANGUAGES, TIME_SIGNATURES, music_meta
from aivo.catalog.presets import FriendlyParams, placeholders, plan, render_workflow, workflow_params
from aivo.config import REPO_ROOT

CAT = Catalog.load(REPO_ROOT / "catalog")

# TextEncodeAceStepAudio1.5's inputs in ComfyUI 0.32 (comfy_extras/nodes_ace.py): all required. Its workflow
# lacked the newer ones and ComfyUI refused it ("Required input is missing: keyscale", seen on RunPod).
ACE15_INPUTS = {
    "clip", "tags", "lyrics", "seed", "bpm", "duration", "timesignature", "language", "keyscale",
    "generate_audio_codes", "cfg_scale", "temperature", "top_p", "top_k", "min_p",
}  # fmt: skip


def meta(description: str, lyrics: str | None = None, instrumental: bool = False, seed: int = 7) -> dict:
    return music_meta(description, lyrics, instrumental, seed)


def test_what_the_description_says_is_used():
    m = meta("Sad piano ballad in D minor, 68 bpm")
    assert (m["bpm"], m["keyscale"]) == (68, "D minor")
    assert meta("synthwave, F# major")["keyscale"] == "F# major"
    assert meta("trailer music in the key of Eb")["keyscale"] == "Eb major"
    assert meta("a viennese waltz")["timesignature"] == "3"
    assert meta("folk song with a 6/8 feel")["timesignature"] == "6"
    assert meta("rock song at 400 bpm")["bpm"] == 220  # what songs use
    # "a minor detail" is not A minor
    assert meta("happy pop, a minor detail: handclaps")["keyscale"] != "A minor"


def test_genre_and_mood_guess_the_rest():
    assert 170 <= meta("liquid drum and bass")["bpm"] <= 178
    assert 120 <= meta("deep house groove")["bpm"] <= 128
    assert 76 <= meta("dreamy lo-fi hip hop for studying")["bpm"] <= 84
    assert meta("dark, brooding cinematic score")["keyscale"].endswith("minor")
    assert meta("happy summer song")["keyscale"].endswith("major")
    assert meta("indie rock")["timesignature"] == "4"


def test_the_songs_of_one_creation_differ():
    for description in ("indie rock", "melancholic indie folk", "happy summer song"):
        for seed in range(20):
            a, b = meta(description, seed=seed), meta(description, seed=seed + 1)
            assert a["keyscale"] != b["keyscale"] and a["bpm"] != b["bpm"], (description, seed)


def test_the_lyrics_language_is_detected_or_left_to_the_model():
    assert meta("pop", "You and me, we are dancing all night, love is in the air")["language"] == "en"
    assert (
        meta("pop", "Ik mis je nog elke dag, de regen valt op het dak en ik weet niet waar je bent")["language"] == "nl"
    )
    assert meta("pop", "Je ne sais pas pourquoi tu es parti, mon amour, la nuit est longue")["language"] == "fr"
    assert meta("pop", "Ich liebe dich und du bist nicht hier, die Nacht ist lang")["language"] == "de"
    assert meta("j-pop", "きみのこえが きこえる 空の向こう")["language"] == "ja"
    assert meta("pop", "Я люблю тебя, ночь длинная")["language"] == "ru"
    assert meta("pop", "la la la, oh oh oh")["language"] == "unknown"  # not sure: ACE-Step decides
    assert meta("pop", "I love you", instrumental=True)["language"] == "unknown"
    assert meta("ambient", None)["language"] == "unknown"


def test_every_value_is_one_the_node_accepts():
    words = ["sad", "happy", "techno", "waltz", "jazz", "in C# minor", "6/8", "Bb major", "120 bpm", "calm", ""]
    for combo, seed in itertools.product(itertools.combinations(words, 2), range(6)):
        m = meta(" ".join(combo), "hello my love", seed=seed)
        assert m["keyscale"] in KEYSCALES and m["timesignature"] in TIME_SIGNATURES and m["language"] in LANGUAGES
        assert 10 <= m["bpm"] <= 300


def test_the_music_workflow_sets_every_input_comfyui_requires():
    fp = FriendlyParams(
        kind="music",
        prompt="melancholic indie folk",
        lyrics="I walk alone tonight, and the city sleeps without you",
        duration="1min",
    )
    pl = plan(CAT, fp, set(CAT.models))
    assert pl.model.id == "ace-step-15"
    wf = render_workflow(pl.model.workflows["t2m"], workflow_params(CAT, pl, fp, pl.model.manifest.variants[0], seed=3))
    assert not placeholders(wf)
    [enc] = [n for n in wf.values() if n["class_type"] == "TextEncodeAceStepAudio1.5"]
    assert set(enc["inputs"]) == ACE15_INPUTS  # and nothing it no longer takes (lyrics_strength)
    assert enc["inputs"]["keyscale"].endswith("minor") and enc["inputs"]["language"] == "en"
    assert pl.model.manifest.max_batch == 1  # one song per run: each its own plan, seed and key


def test_the_music_workflow_samples_as_ace_step_15_was_trained():
    """ACE-Step 1.5 takes timesteps 0..1 (ComfyUI: multiplier 1.0, shift 3; ModelSamplingAuraFlow in its own
    templates). ModelSamplingSD3 sets a multiplier of 1000, right for ACE-Step 1.0: songs came out as a dull,
    boomy drone (almost all their energy below 150 Hz, seen on RunPod)."""
    wf = CAT.get("ace-step-15").workflows["t2m"]
    [sampling] = [n for n in wf.values() if isinstance(n, dict) and "ModelSampling" in n.get("class_type", "")]
    assert sampling["class_type"] == "ModelSamplingAuraFlow" and sampling["inputs"]["shift"] == 3.0


def test_written_lyrics_are_tidied_or_refused():
    from aivo.controller.jobspec import accept_lyrics

    rw = CAT.rewriter
    raw = (
        "<think>\n\n</think>\n**Title: Summer Lights**\n\n**Verse 1:**\nWe run along the shore tonight\n"
        '(soft synths come in)\nThe city hums in neon light\n\n\n\n## CHORUS\n"Hold on, hold on"\n'
        "The night is ours until the dawn\n[pre-chorus]\nOne more time\n夏天的夜晚\n"
    )
    text, why = accept_lyrics(rw, raw, adult=False, original="upbeat synth-pop")
    assert text == (
        "[Verse 1]\nWe run along the shore tonight\nThe city hums in neon light\n\n[Chorus]\nHold on, hold on\n"
        "The night is ours until the dawn\n[Pre-Chorus]\nOne more time"
    ), text
    assert accept_lyrics(rw, "I'm sorry, but I can't write that.", adult=False)[0] is None
    assert accept_lyrics(rw, "[Verse]\nLa", adult=False)[1] == "the lyrics were too short"
    assert accept_lyrics(rw, "<think>still thinking", adult=False)[0] is None
    long = "[Verse]\n" + "\n".join(f"Line number {i} of a very long song that goes on" for i in range(200))
    cut, _ = accept_lyrics(rw, long, adult=False)
    assert cut is not None and len(cut) <= rw.lyrics.max_chars and cut.endswith("goes on")
    teen = "[Verse]\nShe is only fifteen years old tonight\nDancing slowly in the dark"
    assert accept_lyrics(rw, teen, adult=True)[0] is None  # the adult rules apply to lyrics too


def test_written_lyrics_fit_the_song_and_are_asked_for_only_when_needed():
    from aivo.catalog.music import lyrics_length
    from aivo.catalog.presets import lyrics_input, writes_lyrics

    assert "[Verse] of 4 lines" in lyrics_length(30) and "[Bridge]" not in lyrics_length(60)
    assert "[Bridge]" in lyrics_length(120) and "3 minutes" in lyrics_length(180)
    mf = CAT.get("ace-step-15").manifest
    song = FriendlyParams(kind="music", prompt="upbeat synth-pop, female vocals")
    assert writes_lyrics(CAT, mf, song)
    assert not writes_lyrics(CAT, mf, song.model_copy(update={"instrumental": True}))
    assert not writes_lyrics(CAT, mf, song.model_copy(update={"lyrics": "my own words"}))
    text = lyrics_input(CAT, song, 30, version=1)
    assert "song lyrics" in text and "about 30 seconds" in text and "Description: upbeat synth-pop" in text
    assert "different from the obvious take" in text and "{length}" not in text
