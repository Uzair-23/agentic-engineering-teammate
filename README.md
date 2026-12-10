# Agentic Software Engineering Teammate

An AI software-engineering teammate that takes a well-scoped GitHub issue, investigates the repository with code evidence, proposes a structured implementation plan for human approval, applies edits inside an isolated sandbox, runs permitted tests, reviews its own diff, and opens a draft pull request for human review. Its output is a reviewable branch and draft pull request—it never merges pull requests automatically or deploys to production.

## Current Status

**Phase 0: scope and design**

## Planned Stack

| Area | Planned Choice |
|---|---|
| Frontend | Next.js + TypeScript |
| Backend API | FastAPI (Python) |
| Agent Orchestration | LangGraph (durable checkpoints) |
| Primary LLM | Gemini Flash (hosted API) |
| Fallback LLM | Groq (hosted API, disabled behind feature flag until evaluated) |
| Model Routing | Custom LLM Router |
| Database | PostgreSQL |
| Cache / Queue | Redis |
| Background Workers | Celery or dedicated worker service |
| Code Execution | Isolated Docker containers (non-root, restricted) |
| GitHub Integration | GitHub App or OAuth |
| Observability | OpenTelemetry + structured logs (LangSmith optional) |
| Local Deployment | Docker Compose |

## Setup

Setup and local development instructions will be added in **Phase 1** alongside the initial application foundation.
