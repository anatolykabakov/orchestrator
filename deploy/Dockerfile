FROM ubuntu:22.04

ARG USERNAME=${USERNAME:-user}
ARG USER_UID=1000
ARG USER_GID=$USER_UID

ENV DEBIAN_FRONTEND=noninteractive
# Install system packages
RUN apt update && apt install -y \
    # Basic utilities
    curl git git-lfs wget zip unzip tar software-properties-common sudo \
    # Build tools
    cmake g++ gcc make build-essential ninja-build automake libtool autoconf-archive pkg-config \
    # Cross-compilation toolchain (ARM64)
    gcc-aarch64-linux-gnu g++-aarch64-linux-gnu binutils-aarch64-linux-gnu \
    # Python ecosystem
    python3 python3-pip python3-tk python3-matplotlib \
    # Text editors
    nano vim gedit \
    && apt clean && rm -rf /var/lib/apt/lists/*
# Create non-root user and configure environment
RUN groupadd --gid $USER_GID $USERNAME \
    && useradd --uid $USER_UID --gid $USER_GID -m $USERNAME \
    && usermod -aG sudo $USERNAME \
    && echo "$USERNAME ALL=(ALL) NOPASSWD:ALL" > /etc/sudoers.d/$USERNAME \
    && chmod 0440 /etc/sudoers.d/$USERNAME
# Install Python packages and setup symlinks
RUN pip3 install jinja2 pre-commit cmakelang yapf pylint pybind11-stubgen conan
# AI-кодер (aider+qwen) для orchestrator (fix_comments/fix_pipeline/task). ИЗОЛИРУЕМ в
# --target, чтобы пины aider (litellm и пр.) не ломали системный conan; на PATH — тонкий
# враппер (AiderCoder зовёт `aider` по умолчанию).
RUN pip3 install --target=/opt/aider aider-chat \
    && printf '#!/bin/sh\nexport PYTHONPATH=/opt/aider\nexec python3 -m aider "$@"\n' > /usr/local/bin/aider \
    && chmod +x /usr/local/bin/aider
# AIDER_BIN явным путём: в рантайме HOME-маунт кладёт в PATH сломанный хостовый pipx-aider
# (python 3.12) ПЕРЕД /usr/local/bin — он бы перекрыл наш. AiderCoder читает AIDER_BIN первым.
ENV AIDER_BIN=/usr/local/bin/aider
# Install LLVM
RUN wget https://apt.llvm.org/llvm.sh && chmod +x llvm.sh \
    && ./llvm.sh 20 \
    && DEBIAN_FRONTEND=noninteractive apt update \
    && apt install -y clang-tidy-20 clang-format-20 \
    && ln -s /usr/bin/clang-tidy-20 /usr/bin/clang-tidy \
    && ln -s /usr/bin/clang-format-20 /usr/bin/clang-format \
    && clang-tidy --version && clang-format --version \
    && apt clean && rm -rf /var/lib/apt/lists/* llvm.sh
# Сборки реп в verify-гейте: adcu_soc_sw — makerules зовут /usr/bin/time при линковке R5F, а
# CMakePresets.json версии 6 требует CMake ≥ 3.25 (в apt Ubuntu 22.04 — 3.22); <4 — CMake 4 убрал
# совместимость со старыми cmake_minimum_required в зависимостях.
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y time \
    && apt-get clean && rm -rf /var/lib/apt/lists/* \
    && pip3 install "cmake>=3.25,<4"
# Бэги проездов (services/bags.py, MCP orcbags): чтение .bin — player-api-py (+ libva/vdpau для
# видеодекодера внутри), proto — adas-spec; оба из Nexus ADAS.
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y libva-drm2 libva2 libva-x11-2 libvdpau1 \
    && apt-get clean && rm -rf /var/lib/apt/lists/* \
    && pip3 install --extra-index-url https://nexus.adas.e-kama.com/repository/adas-pypi/simple/ \
       player-api-py adas-spec
# GLES2 для сборки из исходников: adas_dev_calibrations (calibration_utils — find_package(OpenGL GLES2))
# и replay surround video (GL-контекст ноды) — без libgles-dev конфигурация падает (15.11, replay!64).
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends libgles-dev \
    && apt-get clean && rm -rf /var/lib/apt/lists/*
# Setup workspace and install zsh
RUN sh -c "$(wget -O- https://github.com/deluan/zsh-in-docker/releases/download/v1.2.1/zsh-in-docker.sh)" -- \
    -p git -p ssh-agent -p 'history-substring-search' \
    -a 'bindkey "\$terminfo[kcuu1]" history-substring-search-up' \
    -a 'bindkey "\$terminfo[kcud1]" history-substring-search-down'
USER $USERNAME
WORKDIR /workspace
# oh-my-zsh + powerlevel10k для пользователя (zsh-in-docker выше ставит всё в /root)
# oh-my-zsh и тема живут в слое образа (/home/$USERNAME), а HOME в оркестратор-контейнере —
# смонтированный домашний каталог хоста (/workspace): поэтому путь ZSH в .zshrc фиксирован, а не
# $HOME. Конфиг p10k — в POWERLEVEL9K_CONFIG_FILE на хосте (~/.p10k.zsh): `p10k configure` пишет
# туда же и переживает пересоздание контейнера; нет файла — копируется пресет lean (без мастера).
RUN sh -c "$(wget -O- https://github.com/ohmyzsh/ohmyzsh/raw/master/tools/install.sh)" "" --unattended \
    && git clone --depth=1 https://github.com/romkatv/powerlevel10k.git "$HOME/.oh-my-zsh/custom/themes/powerlevel10k" \
    && sed -i "s|^export ZSH=.*|export ZSH=\"/home/${USERNAME}/.oh-my-zsh\"|" ~/.zshrc \
    && sed -i 's|^ZSH_THEME=.*|ZSH_THEME="powerlevel10k/powerlevel10k"|' ~/.zshrc \
    && cp "$HOME/.oh-my-zsh/custom/themes/powerlevel10k/config/p10k-lean.zsh" ~/.p10k-default.zsh \
    && sed -i "1i export POWERLEVEL9K_CONFIG_FILE=\"\${HOME}/.p10k.zsh\"\n[[ -f \$POWERLEVEL9K_CONFIG_FILE ]] || cp /home/${USERNAME}/.p10k-default.zsh \$POWERLEVEL9K_CONFIG_FILE 2>/dev/null\nPOWERLEVEL9K_DISABLE_CONFIGURATION_WIZARD=true" ~/.zshrc \
    && echo '[[ -f $POWERLEVEL9K_CONFIG_FILE ]] && source $POWERLEVEL9K_CONFIG_FILE' >> ~/.zshrc \
    && sudo usermod -s /usr/bin/zsh "${USERNAME}"
# zsh: читать .zshrc из слоя образа, даже когда HOME перекрыт маунтом (оркестратор: HOME=/workspace).
# В dev_container HOME и так /home/$USERNAME.
ENV ZDOTDIR=/home/${USERNAME}
ENV SHELL=/usr/bin/zsh
# пакет orchestrator: python3 -m orchestrator.cli из любой директории (~/atom → /workspace/atom)
ENV PYTHONPATH=/workspace/atom
