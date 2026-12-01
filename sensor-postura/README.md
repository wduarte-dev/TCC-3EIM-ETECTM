# Sensor de postura

Monitora a postura pela webcam usando o MoveNet (TFLite). Roda **sem tela** no
Raspberry Pi 3B como serviço do systemd, inicia sozinho no boot e é controlado
pelo comando `postura`.

## Arquivos

| Arquivo | Função |
|---|---|
| `postura_servico.py` | O monitor em si: câmera/vídeo → MoveNet → `postura_logica` → status + log |
| `postura_logica.py` | **Decisão da postura, lógica pura** (4 medidas: ângulo, a/b, c/b, nariz + média móvel + contador): recebe os pontos + a baseline e devolve o estado. Não usa câmera nem OpenCV |
| `test_postura_logica.py` | Testes com pontos sintéticos (4 medidas, contador T3, saída do alerta e prova de equivalência T1) |
| `test_servico_registro.py` | Testes do registro do serviço (eventos, calibração das 4 medidas, `baseline.json`, rotação do CSV) com câmera e detector falsos |
| `postura_ctl.py` | O comando `postura` (status, recalibrar, gravar, janela...) |
| `postura_config.py` | Limiares, tempos e caminhos. **Ajuste os valores aqui.** |
| `instalar.sh` | Instala o serviço do systemd e o comando `postura` |
| `movenet_lightning.tflite` | Modelo de detecção de pose |
| `videos/` | Vídeos de teste (não vão pro Git) |
| `logs/` | Um CSV por dia com todas as medições, **apagado depois de 7 dias** (não vai pro Git) |
| `fotos/` | Última `postura foto` (não vai pro Git) |
| `baseline.json` | Última calibração ao vivo (gerado sozinho, não vai pro Git) |

O programa de coleta do estudo ([`../coleta/`](../coleta/)) importa `DetectorPostura` daqui e
lê `ultimos_keypoints`/`ultimo_letterbox` (os 17 pontos do último quadro). Esses atributos só
são guardados; a decisão do serviço não usa.

## Como funciona

1. **Ao ligar, o sistema fica AGUARDANDO CALIBRAÇÃO.** A câmera fica ligada, mas
   nada é analisado e nenhum alerta é dado. Isso evita calibrar com a cadeira
   vazia ou com a pessoa ainda se ajeitando.
2. **`postura recalibrar`** inicia uma contagem de **10 s** pra pessoa se ajeitar e
   depois coleta **5 s** de amostras. A média vira a **baseline**, a referência de
   postura correta daquela pessoa e daquela câmera.
3. **Quatro medidas** (calibradas no estudo com n = 35 pessoas; substituem os limiares
   provisórios antigos de 12° / 12%, baseados em 1 pessoa, que pegavam ~49% dos casos).
   Todas são relativas à baseline individual e combinadas por **OU lógico** em cada quadro:
   - **Ângulo θ** entre a reta orelha–ombro e a vertical da imagem → detecta inclinação
     lateral. Alerta se $|\theta - \theta_0| > \mathbf{4{,}23^\circ}$.
   - **Razão a/b** (distância orelha–ombro ÷ largura dos ombros) → detecta encurtamento
     aparente do pescoço. Dividir por `b` cancela a distância até a câmera. Alerta se a
     razão **cair** mais de **15,00%** em relação à baseline (aumentar não gera alerta).
   - **Razão c/b** (distância orelha–orelha ÷ largura dos ombros; **principal para projeção
     da cabeça pra frente**) → quando o rosto se aproxima da câmera com os ombros parados,
     `c` cresce e `b` quase não muda. Alerta se `c/b` **subir** mais de **10,24%** em relação
     à baseline (`d_cb > 10,24%`).
   - **Altura relativa do nariz n** = `(y_ombros_medio − y_nariz) ÷ b` → detecta cabeça
     baixa com alta precisão. Alerta se o nariz **cair** mais de **13,80% de b**
     (`n0 − n > 0,138`).
   - Os **3 pontos obrigatórios** continuam sendo orelha + os dois ombros. Se a segunda orelha
     (para `c/b`) ou o nariz não estiverem visíveis na calibração ou num quadro, a medida
     ausente é ignorada naquele quadro sem derrubar a detecção.
4. **Média móvel** de 5 leituras (tira a tremedeira) + **contador**: cada quadro ruim
   soma 1, cada quadro correto desconta 1, e vira ALERTA quando o contador passa de 60
   (`FRAMES_PARA_ALERTA`, 61º quadro; era 15 até 20/11). **Valor provisório:** mirado em
   10–20 s de má postura; a ~4,1 fps (medido no Pi em 18–20/11, com throttling) dá ≈ 15 s, mas
   o fps varia com a carga, então o tempo real é uma faixa. Sem fonte na literatura pro valor.
   **Perder os pontos também é informação (T3):** se o MoveNet perde a pessoa no meio de
   uma sequência ruim (`RUIM → SEM → RUIM → SEM`), é provável que ela esteja encurvada no
   limite do que a câmera capta. Até `PERDAS_TOLERADAS` (5) perdas **seguidas** contam como
   indício (o contador sobe e a tela continua em ATENÇÃO/ALERTA); passou disso, conclui que a
   pessoa saiu do enquadramento, zera e mostra `SEM_USUARIO`. Uma perda sem sequência ruim
   antes não inicia nada. **Trava:** o ALERTA exige que pelo menos **metade** dos quadros do
   ALERTA seja de quadros ruins **medidos** (`MINIMO_RUINS_MEDIDOS`, calculado a partir do
   limiar: 61 quadros → 31), pra não sair majoritariamente de quadros perdidos. Essa metade
   é regra de definição do método, não valor empírico. É **inferência por regras (máquina de
   estados), não IA**. O 5 de `PERDAS_TOLERADAS` é **provisório**, escolha do projeto, a
   definir com os dados do estudo.
   **Saída do ALERTA (20/11):** depois que entra em ALERTA, a tela só volta pra CORRETA com
   `QUADROS_PARA_SAIR_ALERTA` (12) quadros bons **seguidos** (≈ 3 s a 4,1 fps; faixa, depende
   do fps); quadro ruim ou perda no meio reinicia. Ao sair, o contador zera (fim do episódio).
   Nessa janela o CSV grava `status` = CORRETA e `status_exibido` = ALERTA. Valor **provisório**,
   sem fonte; `0` volta à saída instantânea.
5. **Enquadramento (quais pontos a câmera vê):** na contagem da calibração o MoveNet já roda,
   e o status (`pontos_visiveis`) diz se a orelha, o ombro do lado dela e o outro ombro estão
   visíveis (confiança > 0,4). O display mostra isso como 3 pontos (cheio/vazado), e o
   `postura status` mostra `● orelha ○ outro ombro`... Se a calibração falhar, a mensagem diz
   **qual ponto mais faltou** (ex.: `outro ombro fora da imagem (40 de 50 quadros)`). A baseline
   já não usava quadros sem os 3 pontos; continua falhando com menos de 5 quadros válidos.
6. **Nunca para sozinho:** se a câmera cair, reabre e mantém a baseline; se um vídeo
   acabar, volta pra câmera ao vivo (aguardando calibração).
7. **Reinício no mesmo boot** (travou e o systemd religou, ou `postura reiniciar`):
   reaproveita a última baseline. **Boot novo:** sempre aguarda calibração.

## Testes (sem câmera)

```bash
python -m unittest -v        # de dentro de sensor-postura/; só precisa do Python
```

`test_postura_logica.py` testa as 4 medidas (`4,23°`, `15,00%`, `10,24%`, `0,138`), invariância
à escala, degradação segura sem segunda orelha/nariz, média móvel, contador T3 e saída do alerta
com pontos sintéticos. `TesteIgualAoCodigoAntigo` garante retrocompatibilidade da base de ângulo
e `a/b` contra a implementação original.

## Instalação no Raspberry Pi

O `tflite-runtime` só tem pacote até o **Python 3.11**, por isso ele foi compilado
no Pi. As bibliotecas ficam num ambiente virtual **fora** da pasta do repositório
(pra não sumir se a pasta for apagada):

```bash
python3.11 -m venv ~/venv-tcc
source ~/venv-tcc/bin/activate
pip install --upgrade pip
pip install "numpy<2" "opencv-python<4.12" tflite-runtime
```

- `numpy<2`: o tflite-runtime 2.14 foi compilado com o NumPy 1.x.
- `opencv-python<4.12`: as versões novas do OpenCV exigem NumPy 2.

Depois:

```bash
git clone https://github.com/wduarte-dev/tcc-3eim-etectm.git ~/tcc-3eim-etectm
cd ~/tcc-3eim-etectm/sensor-postura
```

**1. Teste manual primeiro** (entre no Pi com `ssh -X` pra ver a janela, com o venv ativado):

```bash
python postura_servico.py --preview
```

Na janela: `r` calibra, `q` encerra.

**2. Se funcionou, instale o serviço** (sem `sudo` na frente, ele pede a senha quando precisa):

```bash
bash instalar.sh
```

Ele acha o `~/venv-tcc` sozinho. Se o venv estiver em outro lugar:
`bash instalar.sh /caminho/do/venv/bin/python`

**Atualizar depois:** `git pull && postura reiniciar`

**Atualização automática:** os serviços `pomodoro` e `postura` rodam `atualizar_codigo.sh` (na raiz do repo) antes de iniciar: `git pull --ff-only origin main`, uma tentativa de até 20 s. Sem rede, com alteração local ou divergência ele só avisa no `journalctl` e o serviço sobe com o código atual (nunca trava a subida). O código novo só vale no próximo boot/restart. Pra desligar: `touch ~/.tcc-sem-atualizar` (`rm` pra voltar). Quem já instalou precisa rodar `bash instalar.sh` de novo uma vez (o serviço antigo não tem essa linha).

## Rodando no Windows (desenvolvimento/demo)

O mesmo código roda no Windows; o Raspberry Pi continua igual. Não há serviço
(systemd): roda-se o monitor direto.

```powershell
py -3.11 -m venv venv-tcc
venv-tcc\Scripts\activate
pip install "numpy<2" opencv-python ai-edge-litert
python postura_servico.py --preview
```

- **Modelo:** não existe `tflite-runtime` pra Windows; o código usa o `ai-edge-litert`
  (ou o TensorFlow completo) sozinho, nessa ordem.
- **Câmera:** usa o backend DirectShow (`CAP_DSHOW`) em vez do V4L2.
- **Comandos:** em outro terminal, `python postura_ctl.py status|recalibrar|gravar N|live|video`.
  Eles falam com o monitor por TCP em `127.0.0.1:47831` (no Linux é socket Unix).
  `iniciar`, `parar`, `reiniciar`, `log` e `janela` dependem do systemd e não existem no Windows.
- **Limite:** FPS e baseline do Windows não valem pro Pi (outra câmera, outra CPU).
  Serve pra desenvolver e demonstrar, não como dado de desempenho do TCC.

## Comandos

```bash
postura status        # o que está rodando agora (fonte, status, baseline, FPS)
postura recalibrar    # contagem de 10s (mostrada no terminal) + 5s de coleta
postura pausar        # pausa a medição e fecha a câmera (igual a segurar o B1 ~5 s)
postura retomar       # volta a medir: contagem de 10s + recalibração
postura gravar 30     # grava 30s da webcam em videos/ (precisa ser mais que 5s)
postura janela        # abre o monitor com a janela da câmera (precisa de ssh -X)
postura foto          # JPEG do último quadro com os 3 pontos e o status (baixe com scp)
postura live          # volta pra câmera ao vivo (fica aguardando calibração)
postura video         # lista os vídeos de videos/ e você escolhe pelo número
postura video 2       # troca direto pro vídeo nº 2
postura log           # acompanha a saída do serviço ao vivo (Ctrl+C sai)
postura parar         # para o serviço
postura iniciar       # liga o serviço
postura reiniciar     # reinicia o serviço
```

### `postura janela`

O serviço roda escondido pelo systemd e não tem tela. O `postura janela` pausa o
serviço, abre o monitor com a janela **no seu terminal** e, quando você fecha
(`q` na janela ou Ctrl+C) ou se der erro, **religa o serviço sozinho**. A baseline
é reaproveitada nos dois sentidos, então não precisa recalibrar.

### `postura foto` (ferramenta de desenvolvimento, T5)

Salva `fotos/postura_foto.jpg` (320 px de largura) com o **último quadro** da câmera, os 3 pontos,
as linhas orelha–ombro e ombro–ombro e o status/desvio/queda. Serve pra conferir enquadramento e
calibração por SSH sem `ssh -X` nem parar o serviço. O comando imprime o `scp` pra baixar:

```bash
postura foto
scp usuario@raspberrypi.local:/caminho/impresso/postura_foto.jpg .
```

O serviço só guarda a referência do último quadro (sem cópia) e só desenha/comprime o JPEG quando o
comando é pedido; o custo no Pi 3B não foi medido. Na banca, quem mostra a câmera ao vivo é o
`postura janela`. Não é recurso do produto final (que não tem SSH).

## Testando com vídeo

1. `postura gravar 30` grava 30 s com a própria webcam do Pi (na mesma posição
   do uso real). Há uma contagem de 5 s pra se ajeitar antes de começar.
2. **Os primeiros 5 s do vídeo têm que ser na postura correta**, porque é com
   eles que o sistema calibra quando analisa o vídeo. Depois disso, faça as
   posturas que quer testar.
3. `postura video` → escolhe o vídeo. Quando ele acaba, o sistema volta pra
   câmera ao vivo e aguarda calibração.

Dica: um vídeo por situação (cabeça pro lado, cabeça baixa, postura correta)
facilita a análise no CSV.

Também dá pra rodar manual: `python postura_servico.py --video nome.mp4`

## Log (dados pro TCC)

`logs/postura_AAAA-MM-DD.csv`, uma linha por frame analisado:

`data_hora, fonte, video, status, angulo, razao_pescoco, desvio_angulo, queda_razao_pct, baseline_angulo, baseline_razao, fps, status_exibido, contador, perdidos_seguidos, ruins_medidos, razao_cb, alta_cb_pct, altura_nariz, queda_nariz, baseline_cb, baseline_nariz`

- `status`: o que **o quadro** mostrou: `CALIBRADO`, `CORRETA`, `ATENCAO`, `ALERTA` ou `SEM_USUARIO`
  (quadro sem os 3 pontos fica `SEM_USUARIO` mesmo quando conta como indício: dado honesto).
- `status_exibido`: a decisão que foi pra tela (numa perda tolerada, continua `ATENCAO`/`ALERTA`).
- `contador`, `perdidos_seguidos`, `ruins_medidos`: estado do contador de alerta (servem pra ajustar N e M).
- `razao_cb`, `alta_cb_pct`, `altura_nariz`, `queda_nariz`, `baseline_cb`, `baseline_nariz`:
  as 2 novas medidas da regra de 4 medidas (suavizadas pela média móvel); vazias quando a outra
  orelha ou o nariz não aparecem acima do limiar de confiança.
- Se o arquivo do dia já existia com as colunas antigas, o serviço começa `postura_AAAA-MM-DD_v2.csv`
  em vez de misturar formatos.
- `data_hora` em ISO **com fuso** (`2026-11-21T14:03:12.345-03:00`), o mesmo relógio do log de
  saúde e dos eventos. Arquivos antigos (até 20/11/2026) estão sem o fuso.
- Cada abertura do arquivo escreve `# versao_codigo=<hash> ...` (qual código gerou os dados). Ler
  com `pd.read_csv(arquivo, comment="#")`.
- **Rotação:** ao abrir o arquivo do dia (e a cada 10 min) apaga os de **mais de 7 dias** e, se a
  pasta passar de **300 MB**, o mais antigo antes disso. **Pra guardar um período (ex.: a validação
  de 18/11), copie o arquivo pra fora de `logs/` antes.**

## Eventos (`~/tcc-logs/eventos_AAAA-MM-DD.csv`)

Além do CSV por quadro, o serviço grava no arquivo de eventos do Pi (ver `registro/README.md`):
cada **mudança** de estado (com o fps quando está analisando), `calibracao_ok` (baseline e quadros
válidos), `calibracao_falhou` (o ponto que faltou) e `servico_iniciou`/`servico_parou` com a versão
do código. Nada disso aparece no journal (o `avisa_pi.py` lê o journal por regex: as mensagens
do terminal não mudaram).

## Display (próximo passo)

Toda a saída de status passa pela função `mostrar_status()` em
`postura_servico.py`. Quando o display OLED estiver pronto, é só ela que muda
(ex.: status `AGUARDANDO_CALIBRACAO` → "Aguardando recalibração...").
