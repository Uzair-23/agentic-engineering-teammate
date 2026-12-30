# Known Limitations

This document records the intentional MVP boundaries and operational limitations of the **Agentic Software Engineering Teammate**.

1. **Language & Test Runner Scope (Python + `pytest` only):**
   - Only repositories using Python (`3.11–3.12`) and `pytest` are supported. Other languages (JavaScript, Go, Rust, etc.) or test runners are rejected as unsupported.
2. **Small Repositories:**
   - Designed for small-to-medium repositories (`REPO_MAX_SIZE_MB=50`, `REPO_MAX_FILE_COUNT=1000`). Large monorepos exceed context and checkout limits.
3. **Container Isolation Boundary:**
   - Coding and test sandboxes run in hardened non-root Docker containers (`network_mode=none`, read-only rootfs, dropped capabilities, resource limits). Because containers share the host Linux kernel, this isolation is acceptable **only for repositories you control**. Multi-tenant untrusted public repositories require microVM isolation (e.g., Firecracker or gVisor).
4. **Dependency Installation Off by Default:**
   - `SANDBOX_DEPENDENCY_INSTALL_ENABLED` defaults to `false`. Missing third-party packages in the base Python sandbox image route cleanly to human review (`dependencies_not_installed`) rather than silently skipping tests. When enabled, only binary wheels (`--only-binary=:all:`) from `pypi.org` / `files.pythonhosted.org` are allowed via `egress-proxy`.
5. **Free-Tier Hosted LLM Throughput:**
   - Built against hosted Groq APIs (`LLM_PRIMARY_MODEL`) with strict RPM/RPD/TPM/TPD rate-limiters and token budgets. Free-tier quotas limit concurrent runs and daily evaluation throughput.
6. **Model Non-Determinism & Small Evaluation Sample:**
   - LLM outputs vary across runs even at `temperature=0.0`. The curated evaluation suite (`16` total cases, `10` in `--suite lite`) provides directional signal with wide 95% Wilson confidence intervals; it is not a general benchmark across arbitrary open-source projects.
7. **Single-VM Deployment:**
   - `docker-compose.prod.yml` targets a single Linux VM. High-availability multi-node PostgreSQL, Redis Sentinel/Cluster, and remote sandbox worker pools are deferred to post-MVP.
8. **Human-in-the-Loop Required:**
   - The system never auto-merges pull requests, never pushes without final human approval, and never deploys to production.
