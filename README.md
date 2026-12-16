# Extrator4Laudo v1.2 — Laudo PDF ▸ Gemini Notebook

Lê os PDFs do **laudo e dos anexos de extração de celular** (os mesmos que o FERA abre) e gera lotes `.txt`
**numerados por origem** (`CHATS_INDIVIDUAIS_WHATSAPP_001.txt`, `CHAMADAS_001.txt`, `LOCALIZACOES_001.txt`...)
para carregar no Gemini Notebook (antigo NotebookLM). **Não precisa do IPED**: basta a pasta do laudo ou um
arquivo PDF. Mesma interface do [Extrator4Iped](https://github.com/edlesil/Extrator4Iped):
**ORIGEM → DESTINO → GERAR LOTES**.

**Download** na [versão mais recente](https://github.com/edlesil/Extrator4Laudo/releases/latest):
- **Windows:** `Extrator4Laudo_v<versão>.zip` (Extrator4Laudo.exe + LEIA-ME.txt);
- **Linux:** `Extrator4Laudo_v<versão>_linux.tar.gz` (Extrator4Laudo + LEIA-ME.txt) — veja [Linux](#linux).

**O caso já foi processado no IPED?** Use o [Extrator4Iped](https://github.com/edlesil/Extrator4Iped)
([site](https://edlesil.github.io/Extrator4Iped/)), que lê o caso do IPED e inclui o OCR das imagens e as
transcrições de áudio.

## Uso
1. Execute `Extrator4Laudo.exe` (Windows) ou `./Extrator4Laudo` (Linux).
2. **ORIGEM**: a pasta do laudo (a que contém o laudo e a pasta `Anexo` com os PDFs de cada aparelho: Eq01,
   Eq02...) ou, em **Iniciar → Origem: arquivo PDF**, um único PDF. São ignorados: cópias divididas
   (pastas `*_PARTES_*` e arquivos `*_parteN` quando o PDF inteiro também está lá), o manual `FERA.pdf`, as
   pastas `files/json/sqlite/locations/sources` do MobileMerger e pastas de caso do IPED.
3. Aguarde a leitura e a contagem no painel **ORIGENS DOS LOTES**. Anexos grandes levam alguns minutos
   (ex.: 94 mil páginas em 4 volumes: cerca de 9 minutos, até ~1 GB de memória).
4. **DESTINO**: pasta onde será criada a subpasta `GeminiNotebook_<caminho da origem>_<data_hora>`.
5. Marque as origens desejadas e clique em **GERAR LOTES** (o mesmo botão cancela).
6. **MultiExtração**: **+ MultiExtração** acrescenta ORIGEM 2, 3... (outros laudos); cada uma gera a sua pasta
   no mesmo DESTINO.
7. **Interrupção**: as origens já concluídas ficam preservadas; selecione a mesma ORIGEM e use
   **Iniciar → Retomar extração interrompida**.

Menu **Configurações**: palavras por lote (padrão 200.000; de 100.000 a 500.000), mínimo de caracteres por item, registros por item (blocos sem data), limite de fontes
e deduplicação.

## Como o PDF é lido
- Cada tabela do anexo é reconhecida pelo **título impresso nela** (`Tabela 12: Chamadas`,
  `Tabela 30: WhatsApp (...)`) e pelo **cabeçalho das colunas**, a partir das linhas desenhadas no PDF.
  Funciona mesmo quando o sumário (marcadores) do PDF vem incompleto ou fora de ordem.
- Linhas quebradas entre páginas são reunidas no mesmo registro.
- **Anexo em vários volumes** (`_1`, `_2`...): lido em sequência, como um único aparelho; tabela dividida entre
  volumes (`Imagens [1/2]` e `[2/2]`) é lida como uma só.
- O PDF é aberto de novo a cada 400 páginas, para a memória não crescer em anexos com dezenas de milhares de
  páginas.

## Origens dos lotes
| Arquivo | Conteúdo |
|---|---|
| `CHATS_GRUPOS_<APP>_NNN` | Conversas em grupo, por aplicativo (WhatsApp, WhatsApp Business, Telegram, Messenger...) |
| `CHATS_INDIVIDUAIS_<APP>_NNN` | Conversas individuais; **SMS e MMS agrupados por contato**, como conversa |
| `CHATS_STATUS_<APP>_NNN` | Status (publicações) do WhatsApp |
| `EMAILS_NNN` | E-mails (assunto, pasta, de, para e texto) |
| `CONTATOS_NNN` | Contatos e contas de usuário |
| `CHAMADAS_NNN` | Chamadas, por dia |
| `LOCALIZACOES_NNN` | Localizações (com link do mapa), torres de celular (ERBs) e redes Wi-Fi |
| `NAVEGACAO_NNN` | Histórico de navegação e buscas |
| `AGENDA_NOTAS_NNN` | Calendário e anotações |
| `EVENTOS_NNN` | Aplicativos (instalação, uso, tráfego de rede) e log de eventos |
| `FINANCEIRO_NNN` | Transações financeiras e cartões |
| `APARELHO_NNN` | Informações gerais, fontes de dados, chip (SIM) e quadros-resumo |
| `ARQUIVOS_NNN` | Arquivos listados no anexo (nome, caminho, tamanho, datas, metadados) |
| `OUTROS_NNN` | Tabelas de título desconhecido (o relatório lista o título de cada uma) |
| `LAUDO_NNN` | Texto do laudo e de outros PDFs da pasta |
| `LINHA_DO_TEMPO_NNN` | Linha do tempo do anexo (**desmarcada**: repete, em ordem de data, o que já está nas outras origens) |

Registros com data saem uma linha por registro, agrupados por dia; registros sem data (contatos, arquivos)
saem em blocos de 200 (ajustável).

## Referências para conferência no laudo
Cada linha (ou conversa) traz o **número do item na tabela** e as **fls. do anexo**:

```
[02/04/2025 14:21:06] Tipo: Realizada (WhatsApp) | Duracao: 00:00:08 | ... (item 6, fls. 11)
```

Em anexo com vários volumes as fls. recomeçam em 1 a cada volume; por isso a referência traz também o volume:
`(item 45531, vol. 2, fls. 2)`. Item que atravessa volumes: `(item 45530, vol. 1, fls. 25950 a vol. 2, fls. 3)`.
A linha `Arquivo:` de cada item diz em qual PDF procurar.

## Arquivos gerados
| Arquivo | Carregar no Gemini Notebook? |
|---|---|
| `<ORIGEM>_NNN.txt` (na pasta `GeminiNotebook_...`) | **Sim** |
| `controle_da_extracao\RELATORIO_EXTRACAO.txt` (operador, estação, PDFs lidos, tabelas de cada anexo e o lote de cada uma, totais) | Não |
| `controle_da_extracao\MANIFESTO_ITENS.csv` (item → lote, anexo, tabela, referência, hash) | Não |
| `controle_da_extracao\ITENS_DESCARTADOS.csv` (item fora dos lotes e o motivo) | Não |
| `controle_da_extracao\HASHES_SHA256_LOTES.txt` (integridade dos lotes) | Não |
| `controle_da_extracao\LOCALIZACOES.kml` (mapa das localizações, Google Earth) | Não |

Cada lote tem no máximo o número de palavras escolhido em **Configurações → Palavras por lote** (padrão
200.000; de 100.000 a 500.000; o programa lê esse valor antes de montar os lotes) e 2,5 milhões de
caracteres, abaixo do limite do Gemini Notebook (500.000 palavras ou 200 MB por fonte). Cada notebook aceita
no máximo 300 fontes.
Desde a v1.2 as palavras são contadas separando também na pontuação (`a|b|c`, `pasta/arquivo.jpg` e
`1.234,56` valem várias) e cada lote tem o teto de caracteres: tabelas densas, sem espaços (listas de
arquivos, endereços de internet), deixavam o lote dentro do limite pela contagem antiga e o Gemini Notebook
recusava a fonte. Item maior que um lote é dividido em partes (`PARTE 1/2`...), sem perder texto.

## Execução local
Tudo roda na estação: não instala nada, não usa internet e não altera os PDFs (são apenas lidos).
PDFs digitalizados (só imagem) não são lidos: o programa não faz OCR.

## Linux
Executável único para PC 64 bits (x86-64), testado no Ubuntu 24.04 e no AlmaLinux 8. Roda em distribuições
com **glibc 2.27 ou mais nova**: Ubuntu 18.04+, Debian 10+, Linux Mint 19+, RHEL/Rocky/AlmaLinux 8+,
Fedora, openSUSE Leap 15+. Precisa de sessão gráfica (X11, ou Wayland com XWayland, padrão nos desktops) e
usa as fontes instaladas no sistema.
```
tar -xzf Extrator4Laudo_v1.2_linux.tar.gz
cd Extrator4Laudo_v1.2_linux
./Extrator4Laudo
```
- A primeira abertura leva alguns segundos (o programa se descompacta em uma pasta temporária).
- Configuração em `~/.config/Extrator4Laudo` (no Windows, em `%APPDATA%\Extrator4Laudo`).
- O executável Linux aceita os mesmos parâmetros da linha de comando:
  `./Extrator4Laudo --origem <pasta do laudo ou PDF> --destino <pasta>`.
- Os lotes gerados no Linux são idênticos aos do Windows (só muda a data/hora de geração).

## Linha de comando (testes)
```
python extrator4laudo.py --origem <pasta do laudo ou PDF> --listar
python extrator4laudo.py --origem <pasta> --destino <pasta> [--grupos CHAMADAS,CONTATOS,...]
      [--incluir-chats-vazios] [--retomar <pasta GeminiNotebook_... interrompida>]
python extrator4laudo.py --origem <laudo1> --origem <laudo2> --destino <pasta>   (MultiExtração)
```

## Gerar o executável
- **Windows:** execute `build_exe.bat` (requer Python 3.10+). Saída: `Extrator4Laudo.exe`, nesta mesma pasta.
- **Linux:** `PYTHON=<python do conda-forge> ./build_linux.sh`. Saída: `dist-linux/Extrator4Laudo`. Use o
  Python do conda-forge com o Tk "xft" (fontes normais na janela e compatível com glibc antiga); o comando
  para criá-lo está no início do `build_linux.sh`.
`extrator4laudo.py` reaproveita rotinas do Extrator4Iped (`iped2notebook.py`: gravação dos lotes,
cabeçalhos, configuração e janela). O fundo com o nome Extrator4Laudo em mosaico (`fundo_laudo.png`) é gerado
por `gerar_fundo.py` com as fontes Segoe UI do Windows.
