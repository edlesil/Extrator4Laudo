#!/bin/sh
# ==========================================================
#  Gera o executavel Linux "Extrator4Laudo" com PyInstaller, nesta pasta.
#  Requisito: Python 3.10+ com tkinter e venv, indicado em PYTHON=...
#  Para a janela ter fontes normais e o executavel rodar em distribuicoes mais
#  antigas (glibc 2.28+), use o Python do conda-forge, que traz o Tk com Xft:
#    micromamba create -p ~/e4l/cf -c conda-forge python=3.12 "tk=8.6.13=xft*" xorg-libxft fontconfig
#    PYTHON=~/e4l/cf/bin/python ./build_linux.sh
#  A internet so e usada aqui, para baixar PyInstaller, Pillow e PyMuPDF.
# ==========================================================
set -e
cd "$(dirname "$0")"
PY="${PYTHON:-python3}"
[ -d .venv-linux ] || "$PY" -m venv .venv-linux
. .venv-linux/bin/activate
# PyMuPDF fixo na versao testada (a 2.x traz onnxruntime/numpy e muda o leitor)
python -m pip install --upgrade pip pyinstaller pillow "pymupdf==1.28.2"
[ -f fundo_laudo.png ] || python gerar_fundo.py
[ -f icone.png ] || python -c "from PIL import Image; Image.open('icone.ico').convert('RGBA').resize((128, 128)).save('icone.png')"
# o .spec tira libstdc++/libgcc_s do pacote: as do sistema de compilacao exigem glibc nova
# e todo Linux de desktop ja tem as suas (o PyMuPDF so precisa de GLIBCXX 3.4.21, GCC 5+)
pyi-makespec --onefile --windowed --strip --name Extrator4Laudo \
  --add-data "$PWD/fundo_laudo.png:." --add-data "$PWD/icone.png:." \
  --specpath build extrator4laudo.py
python - <<'PY'
p = "build/Extrator4Laudo.spec"
s = open(p).read()
assert "pyz = PYZ(" in s
s = "import os\n" + s.replace("pyz = PYZ(", "a.binaries = [b for b in a.binaries if not os.path.basename(b[0])"
                              ".startswith(('libstdc++.so', 'libgcc_s.so'))]\npyz = PYZ(", 1)
open(p, "w").write(s)
PY
pyinstaller --noconfirm --workpath build --distpath "$PWD/dist-linux" build/Extrator4Laudo.spec
rm -rf build
echo
echo "Executavel gerado em: $PWD/dist-linux/Extrator4Laudo"
