# Attribution

FinSearchComp: Towards a Realistic, Expert-Level Evaluation of Financial Search and Reasoning. Liang Hu, Jianpeng Jiao, Jiashuo Liu, Yanle Ren and coauthors (2025), ByteDance Seed / Columbia Business School.

Paper: https://arxiv.org/abs/2509.13160
Source: https://github.com/randomtutu/FinSearchComp
Dataset: https://huggingface.co/datasets/ByteSeedXpert/FinSearchComp
License: CC BY 4.0; full license in LICENSE.

FinMAS v0.6 modifies the distribution by retaining only the 337 records labelled (Global) and removing all 298 (Greater China) records. Retained records, questions and reference/judge fields are unchanged. The JSON is serialized canonically; upstream and filtered SHA-256 values are recorded in data/finsearchcomp_manifest.json. Rebuilding downloads the pinned upstream bytes for verification but persists only Global records. Pilot subsets retain original English questions and reference/judge fields but split solver-visible questions from private grading data. Sampling and added task metadata are described in data/finsearchcomp_manifest.json and scripts/prepare_finsearchcomp.py. The pilot is not an official benchmark leaderboard result.
