FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76

WORKDIR /app

COPY . .

ENV PYTHONPATH=/app
ENV DRY_RUN=true
ENV PYTHONDONTWRITEBYTECODE=1

RUN python -m pip install --disable-pip-version-check --no-cache-dir \
    pytest cryptography numpy jsonschema \
 && python -m compileall -q sentinel.py swarm_router.py aip001_council.py \
       github_actions_evidence.py dissent_store.py dissent_cli.py \
       dissent_witness.py dissent_witness_keygen.py ghost_call_protocol tests

USER 10001:10001

CMD ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]
