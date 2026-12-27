# GO-EUC appliance: the self-hosted GitHub Actions runner for on-prem benchmarkle researches (Nutanix CE).
#
# The image holds only the tools benchmarkle's workflows check for ("Check tooling" in research.yml and image.yml,
# docs/appliance-on-prem-requirements.md). The runner agent itself is NOT in the image: go-euc-runner.sh installs it
# in the persistent volume (/var/lib/go-euc/runner on the host, /runner here), so the agent's self-updates survive a
# rebuild of this image. Built on the appliance by go-euc-runner.sh (the appliance image is built offline).
#
# No sudo and no apt at run time: jobs run as the unprivileged user "runner" (uid 1001).
FROM ubuntu:24.04

ARG DEBIAN_FRONTEND=noninteractive
SHELL ["/bin/bash", "-o", "pipefail", "-c"]

# Base tools, the runner agent's .NET dependencies, and the headless RDP session of benchmarkle's ansible/test.yml
RUN apt-get update -qq \
 && apt-get install -y -qq --no-install-recommends \
      ca-certificates curl gnupg git jq unzip xorriso openssl procps tini \
      libicu74 libkrb5-3 zlib1g libssl3t64 liblttng-ust1t64 \
      python3 python3-venv \
      xvfb xauth x11-utils freerdp3-x11 \
 && rm -rf /var/lib/apt/lists/*

# PowerShell (Microsoft), Terraform and Packer (HashiCorp), gh (GitHub), from their signed apt repositories
RUN install -m 0755 -d /etc/apt/keyrings \
 && curl -fsSL https://packages.microsoft.com/keys/microsoft.asc | gpg --dearmor -o /etc/apt/keyrings/microsoft.gpg \
 && curl -fsSL https://apt.releases.hashicorp.com/gpg | gpg --dearmor -o /etc/apt/keyrings/hashicorp.gpg \
 && curl -fsSL -o /etc/apt/keyrings/githubcli.gpg https://cli.github.com/packages/githubcli-archive-keyring.gpg \
 && . /etc/os-release \
 && echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/microsoft.gpg] https://packages.microsoft.com/ubuntu/${VERSION_ID}/prod ${VERSION_CODENAME} main" > /etc/apt/sources.list.d/microsoft-prod.list \
 && echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/hashicorp.gpg] https://apt.releases.hashicorp.com ${VERSION_CODENAME} main" > /etc/apt/sources.list.d/hashicorp.list \
 && echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/githubcli.gpg] https://cli.github.com/packages stable main" > /etc/apt/sources.list.d/github-cli.list \
 && apt-get update -qq \
 && apt-get install -y -qq --no-install-recommends powershell terraform packer gh \
 && rm -rf /var/lib/apt/lists/*

# Ansible in its own environment: ansible-core below 2.21 (cloud.terraform 4.0.0), with WinRM over NTLM
RUN python3 -m venv /opt/ansible \
 && /opt/ansible/bin/pip install --no-cache-dir --disable-pip-version-check 'ansible-core<2.21' pywinrm requests-ntlm \
 && for tool in ansible ansible-playbook ansible-galaxy ansible-inventory; do ln -s "/opt/ansible/bin/${tool}" "/usr/local/bin/${tool}"; done

RUN useradd --create-home --uid 1001 --shell /bin/bash runner \
 && install -d -o runner -g runner /runner /var/lib/go-euc/tfstate

USER runner
WORKDIR /runner
ENV RUNNER_ALLOW_RUNASROOT=0 \
    TF_IN_AUTOMATION=1 \
    ANSIBLE_HOST_KEY_CHECKING=False \
    GO_EUC_CLAUDE_SOCKET=/run/go-euc-claude/analysis.sock \
    NO_COLOR=1
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["/runner/run.sh"]
