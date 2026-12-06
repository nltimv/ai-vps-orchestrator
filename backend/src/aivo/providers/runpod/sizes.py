"""GPU sizes: aivo's RunPod endpoints, one per size of GPU, each running on several GPU pools.

RunPod's account limit counts the max workers of all endpoints together, and its plans allow FlashBoot on a few
endpoints only. So aivo keeps one endpoint per size of GPU (by memory) instead of one per GPU type, and RunPod
places each worker on whichever of the size's pools has a GPU free: RunPod does the searching. Each engine goes to
the smallest size that fits it (aivo.placement.scorer); it moves up a size when none is free for a while, or after
running out of memory.

Pools are listed best value first: RunPod treats the order as a priority (console), and allows three.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class GpuSize:
    id: str  # the endpoint's name (aivo-<deployment>-<id>) and the jobs' gpu_type
    label: str  # shown in the dashboard: "24 GB GPU"
    pools: tuple[str, ...]  # RunPod GPU pools, best value first (at most three)
    # GPU types in those pools never to use for this size: too slow, a slice of a bigger GPU, or too little RAM
    exclude: tuple[str, ...] = ()


SIZES: tuple[GpuSize, ...] = (
    GpuSize(
        "24gb",
        "24 GB GPU",
        ("ADA_24", "AMPERE_24", "ADA_32_PRO"),  # RTX 4090; RTX 3090, RTX A5000; RTX 5090
        exclude=(
            "NVIDIA L4",  # a quarter of an RTX 4090's speed
            "NVIDIA RTX PRO 6000 Blackwell Server Edition MIG 1g.24gb",  # a slice of a GPU
        ),
    ),
    GpuSize(
        "48gb",
        "48 GB GPU",
        ("ADA_48_PRO", "AMPERE_48"),  # L40S, L40, RTX 6000 Ada; RTX A6000
        exclude=(
            "NVIDIA RTX PRO 6000 Blackwell Server Edition MIG 2g.48gb",  # a slice of a GPU
            "NVIDIA A40",  # RunPod gives it 50 GB of RAM: FLUX.2, LTX-2 and Wan run out of memory (seen)
        ),
    ),
    GpuSize(
        "80gb",
        "80 GB+ GPU",
        ("BLACKWELL_96", "AMPERE_80", "ADA_80_PRO"),  # RTX PRO 6000 (96 GB); A100; H100
    ),
)

BY_ID: dict[str, GpuSize] = {s.id: s for s in SIZES}
