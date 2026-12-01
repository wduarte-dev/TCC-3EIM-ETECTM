#!/usr/bin/env python3
"""
SERVIÇO DE MONITORAMENTO DE POSTURA — TCC (versão headless, Raspberry Pi 3B)

O que mudou em relação ao main-otimizado.py:
- Roda SEM TELA: o status sai no terminal (ou no journal do systemd) pela
  função mostrar_status(). Quando o display OLED estiver pronto, é só essa
  função que muda.
- Calibração SOB DEMANDA: ao ligar (e ao voltar pra câmera ao vivo), fica em
  "aguardando calibração" sem analisar nada, até o usuário rodar
  `postura recalibrar`. Aí vem uma contagem de 10 s e a coleta.
  Exceção: se o programa reiniciar no mesmo boot (travou e o systemd religou),
  reaproveita a última baseline salva.
- NUNCA encerra sozinho: se a câmera cair, tenta reabrir; se um vídeo acabar,
  volta pra câmera ao vivo.
- Recebe ordens do comando `postura` (status, live, video, recalibrar, gravar)
  por um socket Unix, sem precisar reiniciar o programa.
- Grava vídeos de teste com a própria webcam (`postura gravar N`).
- Grava um log CSV por dia na pasta logs/ (rotação de 7 dias, ver registro/).
- Grava cada MUDANÇA de estado e cada calibração em ~/tcc-logs/eventos_AAAA-MM-DD.csv.
- Janela com o vídeo é OPCIONAL (--preview), pra debug via `ssh -X`.

Os cálculos das 4 medidas (ângulo, a/b, c/b, nariz, limiares, média móvel e
contador de alerta) ficam em postura_logica.py (lógica pura, testada sem
câmera). As otimizações do Pi 3B ficam aqui.

Uso manual:
    python3 postura_servico.py                 # headless, câmera ao vivo
    python3 postura_servico.py --preview       # com janela (precisa de ssh -X)
    python3 postura_servico.py --video ruim.mp4
"""
import os
import sys
import csv
import math
import json
import time
import queue
import signal
import socket
import argparse
import threading
from datetime import datetime

import cv2
import numpy as np

from postura_config import (
    CAMINHO_MODELO, DIR_VIDEOS, DIR_LOGS, DIR_FOTOS, FOTO_LARGURA, CAMINHO_SOCKET, FAMILIA_SOCKET, EH_WINDOWS,
    ARQUIVO_BASELINE,
    INDICE_CAMERA, LARGURA, ALTURA,
    LIMIAR_CONFIANCA, DURACAO_CALIBRACAO,
    CONTAGEM_CALIBRACAO, CONTAGEM_GRAVACAO, GRAVACAO_MAX_S,
    INTERVALO_PRINT_S, MAX_FALHAS_LEITURA, ESPERA_CAMERA_S,
    listar_videos,
)
from postura_logica import (
    AvaliadorPostura, metricas, calcular_baseline, media_amostras,
    pontos_visiveis, descrever_falta, PONTOS,
    calcular_razao_cb, calcular_altura_nariz,
    CORRETA, ATENCAO, ALERTA,
)

sys.path.insert(0, os.path.realpath(os.path.join(os.path.dirname(os.path.realpath(__file__)),
                                                 os.pardir, "registro")))
from registro_comum import (  # noqa: E402
    RegistroEventos, ORIGEM_POSTURA, GRUPO_QUADROS, TETO_QUADROS, MAX_DIAS,
    INTERVALO_CONFERE_TETO_S, agora_iso, limpar_antigos, linha_versao, versao_codigo,
)

# Estados em que o fps faz sentido no detalhe do evento (a postura está sendo analisada)
STATUS_COM_FPS = ("CORRETA", "ATENCAO", "ALERTA", "SEM_USUARIO")


def detalhe_estado(status, fps):
    """Detalhe do evento "estado": o status do serviço e, analisando, o fps.
    (No OLED: CORRETA = BOA, ATENCAO = ATENÇÃO, ALERTA = RUIM; ver pomodoro/postura_cliente.py.)"""
    if status in STATUS_COM_FPS and fps:
        return f"{status} fps={fps:.1f}"
    return status

# Índices das articulações no MoveNet (COCO format)
NARIZ = 0
ORELHA_ESQ, ORELHA_DIR = 3, 4
OMBRO_ESQ, OMBRO_DIR = 5, 6

NOME_JANELA = "Monitoramento de Postura - TCC"


# =====================================================================
# CÁLCULOS: ângulo, razão e decisão ficam em postura_logica.py (lógica pura,
# testada sem câmera). Aqui só a parte de imagem (letterbox, MoveNet).
# =====================================================================

def preprocessar_letterbox(frame, tamanho):
    """
    Redimensiona o frame para um quadrado 'tamanho x tamanho' SEM distorcer a
    proporção original (letterbox), preenchendo o espaço sobrando com preto.
    Retorna a imagem processada + os parâmetros necessários para mapear os
    keypoints de volta às coordenadas do frame original.
    """
    h, w = frame.shape[:2]
    escala = tamanho / max(h, w)
    novo_w, novo_h = int(round(w * escala)), int(round(h * escala))

    # INTER_LINEAR (padrão) mantido para não degradar os keypoints.
    redimensionado = cv2.resize(frame, (novo_w, novo_h))

    pad_w = tamanho - novo_w
    pad_h = tamanho - novo_h
    topo, base = pad_h // 2, pad_h - pad_h // 2
    esquerda, direita = pad_w // 2, pad_w - pad_w // 2

    padronizado = cv2.copyMakeBorder(
        redimensionado, topo, base, esquerda, direita,
        cv2.BORDER_CONSTANT, value=(0, 0, 0)
    )
    padronizado = cv2.cvtColor(padronizado, cv2.COLOR_BGR2RGB)

    return padronizado, escala, esquerda, topo


def desnormalizar_keypoint(kp_x_norm, kp_y_norm, tamanho, escala, offset_x, offset_y):
    """
    Converte a coordenada normalizada (0-1) retornada pelo modelo, que está
    relativa ao quadrado com letterbox, de volta para pixels no frame original.
    """
    x_no_quadrado = kp_x_norm * tamanho
    y_no_quadrado = kp_y_norm * tamanho
    x_original = (x_no_quadrado - offset_x) / escala
    y_original = (y_no_quadrado - offset_y) / escala
    return int(x_original), int(y_original)


def carregar_classe_interpretador():
    """Aceita tflite_runtime, ai_edge_litert (sucessor do tflite_runtime) ou TensorFlow completo."""
    try:
        from tflite_runtime.interpreter import Interpreter
    except ImportError:
        try:
            from ai_edge_litert.interpreter import Interpreter
        except ImportError:
            from tensorflow.lite.python.interpreter import Interpreter
    return Interpreter


class DetectorPostura:
    """Encapsula o MoveNet. A inferência é a mesma do main-otimizado.py."""

    def __init__(self):
        # OTIMIZAÇÃO 1: OpenCV em 1 thread, sobrando núcleos pro TFLite.
        cv2.setNumThreads(1)

        # OTIMIZAÇÃO 2: TFLite usando (núcleos - 1) threads → 3 no Pi 3B.
        num_threads = max(1, (os.cpu_count() or 4) - 1)
        Interpreter = carregar_classe_interpretador()
        self.interpretador = Interpreter(model_path=CAMINHO_MODELO, num_threads=num_threads)
        self.interpretador.allocate_tensors()

        detalhes_entrada = self.interpretador.get_input_details()
        detalhes_saida = self.interpretador.get_output_details()
        self.indice_entrada = detalhes_entrada[0]['index']
        self.indice_saida = detalhes_saida[0]['index']
        self.dtype_esperado = detalhes_entrada[0]['dtype']
        self.tamanho_entrada = detalhes_entrada[0]['shape'][1]  # normalmente 192 no Lightning
        # confiança dos 3 pontos no último quadro (orelha, ombro do lado da orelha, outro
        # ombro), mesmo quando o quadro não vale: é o que a tela de enquadramento mostra
        self.ultimas_confiancas = (0.0, 0.0, 0.0)
        # c/b (orelha-orelha ÷ ombros) e altura relativa do nariz no último quadro válido;
        # None se a outra orelha ou o nariz não apareceram acima do limiar
        self.ultima_razao_cb = None
        self.ultima_altura_nariz = None
        # coleta/ (estudo de validação): os 17 pontos crus (y, x, conf normalizados) e o
        # letterbox do último quadro, pra gravar tudo sem rodar o modelo duas vezes.
        # Só leitura: a decisão do serviço não usa estes dois atributos.
        self.ultimos_keypoints = None
        self.ultimo_letterbox = None

    def detectar_metricas_postura(self, frame, limiar_confianca):
        """
        Retorna (angulo_bruto, razao_pescoco, pontos) ou (None, None, None).
        Requer orelha esquerda + os DOIS ombros com confiança suficiente.
        Também atualiza self.ultima_razao_cb (se outra orelha visível) e
        self.ultima_altura_nariz (se nariz visível).
        """
        tamanho = self.tamanho_entrada
        entrada_img, escala, offset_x, offset_y = preprocessar_letterbox(frame, tamanho)

        # OTIMIZAÇÃO 4: sem cópia extra quando o dtype já bate.
        entrada_tensor = entrada_img[np.newaxis, ...].astype(self.dtype_esperado, copy=False)
        self.interpretador.set_tensor(self.indice_entrada, entrada_tensor)

        self.interpretador.invoke()
        keypoints = self.interpretador.get_tensor(self.indice_saida)[0][0]
        self.ultimos_keypoints = keypoints
        self.ultimo_letterbox = (tamanho, escala, offset_x, offset_y)

        orelha_y, orelha_x, conf_orelha = keypoints[ORELHA_ESQ]
        ombro_esq_y, ombro_esq_x, conf_ombro_esq = keypoints[OMBRO_ESQ]
        ombro_dir_y, ombro_dir_x, conf_ombro_dir = keypoints[OMBRO_DIR]
        self.ultimas_confiancas = (float(conf_orelha), float(conf_ombro_esq), float(conf_ombro_dir))

        self.ultima_razao_cb = None
        self.ultima_altura_nariz = None
        if (conf_orelha <= limiar_confianca or conf_ombro_esq <= limiar_confianca
                or conf_ombro_dir <= limiar_confianca):
            return None, None, None

        x_orelha, y_orelha = desnormalizar_keypoint(orelha_x, orelha_y, tamanho, escala, offset_x, offset_y)
        x_ombro_esq, y_ombro_esq = desnormalizar_keypoint(ombro_esq_x, ombro_esq_y, tamanho, escala, offset_x, offset_y)
        x_ombro_dir, y_ombro_dir = desnormalizar_keypoint(ombro_dir_x, ombro_dir_y, tamanho, escala, offset_x, offset_y)

        pontos = (x_orelha, y_orelha, x_ombro_esq, y_ombro_esq, x_ombro_dir, y_ombro_dir)
        angulo_bruto, razao_pescoco = metricas(pontos)
        if angulo_bruto is None:   # ombros coincidentes: sem escala, conta como sem detecção
            return None, None, None
        orelha_d_y, orelha_d_x, conf_orelha_d = keypoints[ORELHA_DIR]
        if conf_orelha_d > limiar_confianca:
            x_orelha_d, y_orelha_d = desnormalizar_keypoint(orelha_d_x, orelha_d_y, tamanho, escala, offset_x, offset_y)
            self.ultima_razao_cb = calcular_razao_cb(x_orelha, y_orelha, x_orelha_d, y_orelha_d,
                                                     x_ombro_esq, y_ombro_esq, x_ombro_dir, y_ombro_dir)
        nariz_y, nariz_x, conf_nariz = keypoints[NARIZ]
        if conf_nariz > limiar_confianca:
            x_nariz, y_nariz = desnormalizar_keypoint(nariz_x, nariz_y, tamanho, escala, offset_x, offset_y)
            self.ultima_altura_nariz = calcular_altura_nariz(x_nariz, y_nariz,
                                                             x_ombro_esq, y_ombro_esq, x_ombro_dir, y_ombro_dir)
        return angulo_bruto, razao_pescoco, pontos


def desenhar_pontos(frame, pontos):
    x_orelha, y_orelha, x_ombro_esq, y_ombro_esq, x_ombro_dir, y_ombro_dir = pontos
    cv2.circle(frame, (x_orelha, y_orelha), 6, (255, 0, 0), -1)
    cv2.circle(frame, (x_ombro_esq, y_ombro_esq), 6, (0, 255, 255), -1)
    cv2.circle(frame, (x_ombro_dir, y_ombro_dir), 6, (0, 255, 255), -1)
    cv2.line(frame, (x_orelha, y_orelha), (x_ombro_esq, y_ombro_esq), (255, 255, 255), 2)
    cv2.line(frame, (x_ombro_esq, y_ombro_esq), (x_ombro_dir, y_ombro_dir), (255, 255, 255), 1)


def abrir_camera():
    """Abre a webcam com as otimizações do Pi 3B. Retorna None se não abrir."""
    # OTIMIZAÇÃO 5: backend nativo de cada sistema (V4L2 no Linux/Pi).
    if EH_WINDOWS:
        backend = cv2.CAP_DSHOW
    elif sys.platform.startswith("linux"):
        backend = cv2.CAP_V4L2
    else:
        backend = cv2.CAP_ANY
    cap = cv2.VideoCapture(INDICE_CAMERA, backend)
    if not cap.isOpened():
        cap.release()
        return None
    # OTIMIZAÇÃO 6: MJPG (a câmera comprime; sem efeito se não suportar).
    cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, LARGURA)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, ALTURA)
    # OTIMIZAÇÃO 7: buffer de 1 frame, sempre o mais recente.
    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
    return cap


# =====================================================================
# LOG EM CSV — um arquivo por dia em logs/, com rotação (ver registro/README.md):
# apaga os de mais de 7 dias e, passando de 300 MB, o mais antigo antes disso.
# Horário ISO com fuso (mesmo relógio da saúde e dos eventos) e uma linha
# "# versao_codigo=..." a cada abertura: ler com pd.read_csv(..., comment="#").
# =====================================================================

class LogCSV:
    CABECALHO = [
        "data_hora", "fonte", "video", "status",
        "angulo", "razao_pescoco", "desvio_angulo", "queda_razao_pct",
        "baseline_angulo", "baseline_razao", "fps",
        # T3 + 4 medidas (ângulo, a/b, c/b, nariz)
        "status_exibido", "contador", "perdidos_seguidos", "ruins_medidos",
        "razao_cb", "alta_cb_pct", "altura_nariz", "queda_nariz",
        "baseline_cb", "baseline_nariz",
    ]

    def __init__(self, pasta, versao=None):
        self.pasta = pasta
        os.makedirs(pasta, exist_ok=True)
        self.versao = versao if versao is not None else versao_codigo()
        self.data_atual = None
        self.arquivo = None
        self.escritor = None
        self.ultimo_flush = 0.0
        self.ultima_conferencia = 0.0

    def _garantir_arquivo(self):
        hoje = datetime.now().strftime("%Y-%m-%d")
        if hoje == self.data_atual:
            if time.monotonic() - self.ultima_conferencia > INTERVALO_CONFERE_TETO_S:
                self.ultima_conferencia = time.monotonic()
                limpar_antigos(self.pasta, GRUPO_QUADROS, max_dias=MAX_DIAS, teto_bytes=TETO_QUADROS)
            return
        self.fechar()
        limpar_antigos(self.pasta, GRUPO_QUADROS, max_dias=MAX_DIAS, teto_bytes=TETO_QUADROS)
        self.ultima_conferencia = time.monotonic()
        caminho = os.path.join(self.pasta, f"postura_{hoje}.csv")
        versao = 2
        while os.path.exists(caminho) and not self._mesmo_cabecalho(caminho):
            # arquivo do dia com colunas antigas: começa outro em vez de misturar formatos
            caminho = os.path.join(self.pasta, f"postura_{hoje}_v{versao}.csv")
            versao += 1
        novo = not os.path.exists(caminho)
        self.arquivo = open(caminho, "a", newline="", encoding="utf-8")
        self.escritor = csv.writer(self.arquivo)
        if novo:
            self.escritor.writerow(self.CABECALHO)
        self.arquivo.write(linha_versao("postura", self.versao))
        self.data_atual = hoje

    def _mesmo_cabecalho(self, caminho):
        try:
            with open(caminho, encoding="utf-8") as f:
                return f.readline().strip() == ",".join(self.CABECALHO)
        except OSError:
            return False

    def registrar(self, **campos):
        try:
            self._garantir_arquivo()
            linha = []
            for coluna in self.CABECALHO:
                valor = campos.get(coluna, "")
                if isinstance(valor, float):
                    valor = f"{valor:.3f}"
                elif isinstance(valor, str):
                    valor = valor.replace("#", "n.")   # "#" viraria comentário no pandas
                linha.append("" if valor is None else valor)
            self.escritor.writerow(linha)
            agora = time.time()
            if agora - self.ultimo_flush > 2.0:  # grava no cartão a cada 2s, não a cada frame
                self.arquivo.flush()
                self.ultimo_flush = agora
        except OSError as erro:
            print(f"[LOG] Falha ao gravar CSV: {erro}", flush=True)

    def fechar(self):
        if self.arquivo:
            self.arquivo.flush()
            self.arquivo.close()
        self.arquivo = None
        self.escritor = None
        self.data_atual = None


# =====================================================================
# BASELINE SALVA — só vale dentro do mesmo boot
# =====================================================================

def horario_do_boot():
    """Momento (epoch) em que o Pi ligou, lido do kernel. None se não der pra saber."""
    try:
        with open("/proc/stat", encoding="utf-8") as f:
            for linha in f:
                if linha.startswith("btime"):
                    return float(linha.split()[1])
    except OSError:
        pass
    return None


def salvar_baseline(baseline_angulo, baseline_razao, baseline_cb=None, baseline_nariz=None):
    dados = {
        "baseline_angulo": baseline_angulo,
        "baseline_razao": baseline_razao,
        "baseline_cb": baseline_cb,
        "baseline_nariz": baseline_nariz,
        "salvo_em": time.time(),
    }
    temporario = ARQUIVO_BASELINE + ".tmp"
    try:
        with open(temporario, "w", encoding="utf-8") as f:
            json.dump(dados, f, indent=2)
        os.replace(temporario, ARQUIVO_BASELINE)  # troca atômica: nunca fica meio escrito
    except OSError as erro:
        print(f"Aviso: não consegui salvar a baseline: {erro}", flush=True)


def carregar_baseline_do_mesmo_boot():
    """
    Devolve (angulo, razao, cb, nariz) se a baseline salva for de DEPOIS do último boot,
    ou seja, o programa só reiniciou (travou, `postura reiniciar`...).
    Se o Pi acabou de ligar, devolve None: o usuário tem que recalibrar.
    Arquivos antigos (só angulo e razao) carregam com cb=None, nariz=None.
    """
    boot = horario_do_boot()
    if boot is None or not os.path.isfile(ARQUIVO_BASELINE):
        return None
    try:
        with open(ARQUIVO_BASELINE, encoding="utf-8") as f:
            dados = json.load(f)
        if dados["salvo_em"] > boot:
            cb = dados.get("baseline_cb")
            nariz = dados.get("baseline_nariz")
            return (
                float(dados["baseline_angulo"]),
                float(dados["baseline_razao"]),
                float(cb) if cb is not None else None,
                float(nariz) if nariz is not None else None,
            )
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


# =====================================================================
# MONITOR — o "motor" que nunca para
# =====================================================================

TEXTO_AGUARDANDO = "AGUARDANDO CALIBRAÇÃO (digite: postura recalibrar)"
TEXTO_PAUSADO = "MEDIÇÃO PAUSADA: câmera desligada (digite: postura retomar)"


class MonitorPostura:

    def __init__(self, preview=False, video_inicial=None):
        self.detector = DetectorPostura()
        self.eventos = RegistroEventos("postura")
        self.log = LogCSV(DIR_LOGS, versao=self.eventos.versao)
        self._status_evento = None   # último status gravado no arquivo de eventos
        self.comandos = queue.Queue()
        self.lock = threading.Lock()
        self.rodando = True
        self.preview = preview
        self.video_inicial = video_inicial

        # Baseline guardada pra próxima sessão AO VIVO, sem recalibrar.
        # Vem de: reinício no mesmo boot, ou queda/reconexão da câmera.
        self._baseline_guardada = None if video_inicial else carregar_baseline_do_mesmo_boot()
        if self._baseline_guardada:
            print("Reinício no mesmo boot: reaproveitando a última baseline.", flush=True)
        self._recalibrar_pendente = False

        self.estado = {
            "fonte": "-", "video": None, "status": "INICIANDO", "texto": "Iniciando...",
            "desvio_angulo": None, "queda_razao_pct": None,
            "alta_cb_pct": None, "queda_nariz": None,
            "baseline_angulo": None, "baseline_razao": None,
            "baseline_cb": None, "baseline_nariz": None,
            "fps": 0.0, "atualizado": None,
            "pontos_visiveis": None,   # {orelha, ombro_orelha, outro_ombro: bool}; None = sem análise
            "inicio": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            # contadores que o `postura` acompanha pra saber quando terminou
            "calibracao": {"id": 0, "ok": None, "msg": ""},
            "gravacao": {"id": 0, "ok": None, "msg": "", "arquivo": None},
        }
        self._ultimo_quadro = None   # (frame, pontos, linhas) pro `postura foto`
        self._status_impresso = None
        self._texto_impresso = None
        self._ultimo_print = 0.0

    # ---------------- saída ----------------

    def mostrar_status(self, status, texto, forcar=False, **extras):
        """
        ÚNICO ponto de saída do status pro usuário.
        Hoje: imprime no terminal / journal (sem inundar: só quando muda ou a
        cada INTERVALO_PRINT_S). Futuro: desenhar no display OLED aqui
        (ex: status AGUARDANDO_CALIBRACAO → "Aguardando recalibração...").
        """
        agora = time.time()
        with self.lock:
            self.estado.update(extras)
            self.estado["status"] = status
            self.estado["texto"] = texto
            self.estado["atualizado"] = datetime.now().strftime("%H:%M:%S")
            fonte, video = self.estado["fonte"], self.estado["video"]
            fps_atual = self.estado.get("fps") or 0.0

        if status != self._status_evento:     # eventos: só quando o estado MUDA
            self._status_evento = status
            self.eventos.registrar(ORIGEM_POSTURA, "estado", detalhe_estado(status, fps_atual))

        imprimir = (
            status != self._status_impresso
            or (forcar and texto != self._texto_impresso)
            or agora - self._ultimo_print >= INTERVALO_PRINT_S
        )
        if imprimir:
            if fonte == "live":
                rotulo = "AO VIVO"
            elif fonte == "video":
                rotulo = f"VIDEO {os.path.basename(video or '')}"
            else:
                rotulo = "-"
            print(f"[{datetime.now():%H:%M:%S}] [{rotulo}] {texto}", flush=True)
            self._status_impresso = status
            self._texto_impresso = texto
            self._ultimo_print = agora

        # >>> DISPLAY OLED: quando estiver pronto, desenhar o status aqui. <<<

    def _mostrar_preview(self, frame, linhas, pontos=None):
        """Janela opcional (--preview). linhas = [(texto, cor_bgr), ...]
        Também guarda o quadro (só a referência, sem custo) pro `postura foto` (T5)."""
        with self.lock:
            self._ultimo_quadro = (frame, pontos, [t for t, _ in linhas])
        if not self.preview:
            return
        y = 40
        for texto, cor in linhas:
            cv2.putText(frame, texto, (20, y), cv2.FONT_HERSHEY_SIMPLEX, 0.7, cor, 2, cv2.LINE_AA)
            y += 35
        cv2.imshow(NOME_JANELA, frame)
        tecla = cv2.waitKey(1) & 0xFF
        if tecla == ord('q'):
            print("Encerrado pela tecla 'q' na janela.", flush=True)
            self.rodando = False
        elif tecla == ord('r'):
            self.comandos.put(("recalibrar", None))

    def _registrar_fim(self, chave, **campos):
        """Marca o fim de uma calibração/gravação (o `postura` espera por isso)."""
        with self.lock:
            anterior = self.estado[chave]
            self.estado[chave] = dict(anterior, id=anterior["id"] + 1, **campos)

    # ---------------- utilidades ----------------

    def _visiveis(self):
        """{orelha, ombro_orelha, outro_ombro: bool} do último quadro analisado (vai no status)."""
        return pontos_visiveis(self.detector.ultimas_confiancas, LIMIAR_CONFIANCA)

    def _pegar_comando(self):
        try:
            return self.comandos.get_nowait()
        except queue.Empty:
            return None

    def _dormir(self, segundos):
        fim = time.time() + segundos
        # sai antes se chegar um comando, pra reagir na hora
        while self.rodando and time.time() < fim and self.comandos.empty():
            time.sleep(0.1)

    @staticmethod
    def _ler_frame(cap):
        retorno, frame = cap.read()
        if not retorno or frame is None:
            return None
        return cv2.flip(frame, 1)  # espelho, igual ao original

    @staticmethod
    def _caminho_video(arquivo):
        return arquivo if os.path.isabs(arquivo) else os.path.join(DIR_VIDEOS, arquivo)

    # ---------------- laço principal ----------------

    def executar(self):
        threading.Thread(target=self._servidor_comandos, daemon=True).start()
        proxima = ("video", self.video_inicial) if self.video_inicial else ("live", None)
        try:
            while self.rodando:
                if proxima[0] == "pausar":
                    proxima = self._pausado()
                    continue
                proxima = self._sessao(*proxima)
        finally:
            self.log.fechar()
            self.eventos.servico_parou("postura")
            self.eventos.fechar()
            if self.preview:
                cv2.destroyAllWindows()
            try:
                os.remove(CAMINHO_SOCKET)
            except OSError:
                pass
            print("Serviço de postura encerrado.", flush=True)

    def _sessao(self, tipo, arquivo):
        """Abre uma fonte (câmera ou vídeo), monitora e devolve a próxima fonte."""
        with self.lock:  # fonte nova: descarta medidas da anterior
            self.estado.update(baseline_angulo=None, baseline_razao=None,
                               baseline_cb=None, baseline_nariz=None,
                               desvio_angulo=None, queda_razao_pct=None,
                               alta_cb_pct=None, queda_nariz=None, fps=0.0)
        if tipo == "live":
            resultado = self._esperar_camera()
            if isinstance(resultado, tuple):
                return resultado  # chegou um pedido de vídeo enquanto esperava a câmera
            cap, fps_video = resultado, None
        else:
            self._baseline_guardada = None  # vídeo novo: a baseline ao vivo não vale mais
            cap = cv2.VideoCapture(self._caminho_video(arquivo))
            if not cap.isOpened():
                cap.release()
                print(f"Não consegui abrir o vídeo '{arquivo}'. Voltando pra câmera ao vivo.", flush=True)
                return ("live", None)
            fps_video = cap.get(cv2.CAP_PROP_FPS)
            if not fps_video or fps_video <= 1 or fps_video > 240:
                fps_video = 30.0

        with self.lock:
            self.estado["fonte"] = tipo
            self.estado["video"] = arquivo
        try:
            return self._monitorar(cap, tipo, fps_video)
        finally:
            cap.release()

    def _esperar_camera(self):
        """Tenta abrir a webcam até conseguir. Nunca desiste."""
        tentativa = 0
        while self.rodando:
            comando = self._pegar_comando()
            if comando:
                if comando[0] in ("video", "pausar"):
                    return comando
                if comando[0] == "recalibrar":
                    self._recalibrar_pendente = True  # calibra assim que a câmera voltar
            cap = abrir_camera()
            if cap is not None:
                if cap.read()[0]:
                    return cap
                cap.release()
            tentativa += 1
            with self.lock:
                self.estado["fonte"] = "live"
                self.estado["video"] = None
            self.mostrar_status(
                "SEM_CAMERA",
                f"Câmera não encontrada (tentativa {tentativa}). Tentando de novo em {ESPERA_CAMERA_S}s...",
                forcar=True, pontos_visiveis=None,
            )
            self._dormir(ESPERA_CAMERA_S)
        return ("live", None)

    def _pausado(self):
        """
        Medição pausada (B1 segurado ~5 s ou `postura pausar`). A câmera já foi fechada
        pela sessão (economiza CPU e corrente; não medido). Espera `retomar` e, ao
        retomar, volta pra câmera ao vivo já recalibrando (a pessoa pode ter mudado de
        lugar). Pausa e retomada vão pro arquivo de eventos.
        """
        self._baseline_guardada = None
        self.eventos.registrar(ORIGEM_POSTURA, "medicao_pausada", "")
        with self.lock:
            self.estado.update(fonte="live", video=None, baseline_angulo=None, baseline_razao=None,
                               baseline_cb=None, baseline_nariz=None,
                               desvio_angulo=None, queda_razao_pct=None,
                               alta_cb_pct=None, queda_nariz=None, fps=0.0)
        while self.rodando:
            comando = self._pegar_comando()
            if comando and comando[0] in ("retomar", "recalibrar", "live", "video"):
                self.eventos.registrar(ORIGEM_POSTURA, "medicao_retomada", "")
                if comando[0] == "video":
                    return comando
                self._recalibrar_pendente = True
                return ("live", None)
            self.mostrar_status("PAUSADO", TEXTO_PAUSADO, pontos_visiveis=None)
            self._dormir(1.0)
        return ("live", None)

    def _calibrar(self, cap, tipo, fps_video):
        """
        Ao vivo: contagem regressiva de CONTAGEM_CALIBRACAO s + DURACAO_CALIBRACAO s de coleta.
        Vídeo: usa os primeiros DURACAO_CALIBRACAO segundos DO VÍDEO (contados
        em frames, porque o Pi processa mais devagar que o tempo real).
        Retorna ("ok", (b_ang, b_razao, b_cb, b_nariz)) | ("falhou",) | ("fim",) | ("trocar", comando)
        """
        falhas = 0

        # --- Passo 1: contagem regressiva (só ao vivo) ---
        if tipo == "live":
            fim_contagem = time.time() + CONTAGEM_CALIBRACAO
            while self.rodando:
                restante = fim_contagem - time.time()
                if restante <= 0:
                    break
                comando = self._pegar_comando()
                if comando and comando[0] in ("live", "video"):
                    return ("trocar", comando)
                frame = self._ler_frame(cap)
                if frame is None:
                    falhas += 1
                    if falhas >= MAX_FALHAS_LEITURA:
                        return ("fim",)
                    time.sleep(0.05)
                    continue
                falhas = 0
                segundos = math.ceil(restante)
                # roda o MoveNet na contagem também: é aqui que a pessoa se ajeita olhando
                # os 3 pontos no display (enquadramento, T2')
                _, _, pontos = self.detector.detectar_metricas_postura(frame, LIMIAR_CONFIANCA)
                if pontos is not None and self.preview:
                    desenhar_pontos(frame, pontos)
                self.mostrar_status("CONTAGEM", f"Fique na postura CORRETA. Calibrando em {segundos}s...",
                                    forcar=True, pontos_visiveis=self._visiveis())
                self._mostrar_preview(frame, [
                    ("Fique na postura CORRETA", (0, 255, 255)),
                    (f"Calibrando em {segundos}s", (0, 255, 255)),
                ], pontos)

        # --- Passo 2: coleta de amostras ---
        amostras_angulo, amostras_razao, amostras_cb, amostras_nariz = [], [], [], []
        faltas = {nome: 0 for nome in PONTOS}   # em quantos quadros cada ponto não apareceu
        inicio = time.time()
        frames_lidos = 0
        frames_alvo = int(DURACAO_CALIBRACAO * fps_video) if tipo == "video" else None

        while self.rodando:
            if tipo == "live" and time.time() - inicio >= DURACAO_CALIBRACAO:
                break
            if tipo == "video" and frames_lidos >= frames_alvo:
                break

            comando = self._pegar_comando()
            if comando and comando[0] in ("live", "video"):
                return ("trocar", comando)

            frame = self._ler_frame(cap)
            if frame is None:
                if tipo == "video":
                    break  # vídeo acabou durante a calibração: usa o que tiver
                falhas += 1
                if falhas >= MAX_FALHAS_LEITURA:
                    return ("fim",)
                time.sleep(0.05)
                continue
            falhas = 0
            frames_lidos += 1

            angulo_bruto, razao_pescoco, pontos = self.detector.detectar_metricas_postura(frame, LIMIAR_CONFIANCA)
            visiveis = self._visiveis()
            for nome, visivel in visiveis.items():
                faltas[nome] += 0 if visivel else 1
            if angulo_bruto is not None and razao_pescoco is not None:
                amostras_angulo.append(angulo_bruto)
                amostras_razao.append(razao_pescoco)
                cb = getattr(self.detector, "ultima_razao_cb", None)
                if cb is not None:
                    amostras_cb.append(cb)
                nariz = getattr(self.detector, "ultima_altura_nariz", None)
                if nariz is not None:
                    amostras_nariz.append(nariz)
                if self.preview:
                    desenhar_pontos(frame, pontos)

            if tipo == "live":
                restante = max(0.0, DURACAO_CALIBRACAO - (time.time() - inicio))
            else:
                restante = max(0.0, (frames_alvo - frames_lidos) / fps_video)
            self.mostrar_status(
                "CALIBRANDO",
                f"Calibrando... fique parado ({math.ceil(restante)}s)",
                forcar=True, pontos_visiveis=visiveis,
            )
            self._mostrar_preview(frame, [(f"Calibrando... {restante:0.1f}s", (0, 255, 0))], pontos)

        if not self.rodando:
            return ("fim",)

        baseline = calcular_baseline(amostras_angulo, amostras_razao)
        if baseline is None:
            falta = descrever_falta(faltas, frames_lidos)
            if falta:
                msg = f"Calibração falhou: {falta}. Deixe os três pontos cheios no display."
            else:
                msg = "Calibração falhou (poucas detecções válidas). Confira se você aparece na câmera."
            # na tela fica cheio o ponto que apareceu em pelo menos metade dos quadros
            resumo = {nome: faltas[nome] * 2 < max(frames_lidos, 1) for nome in PONTOS}
            self.eventos.registrar(ORIGEM_POSTURA, "calibracao_falhou",
                                   f"{tipo} {falta or 'poucas deteccoes validas'} "
                                   f"validos={len(amostras_angulo)}/{frames_lidos}")
            self.mostrar_status("CALIBRACAO_FALHOU", msg, forcar=True, pontos_visiveis=resumo)
            self._registrar_fim("calibracao", ok=False, msg=msg)
            return ("falhou",)

        baseline_angulo, baseline_razao = baseline
        baseline_cb = media_amostras(amostras_cb)
        baseline_nariz = media_amostras(amostras_nariz)

        if tipo == "live":
            salvar_baseline(baseline_angulo, baseline_razao, baseline_cb, baseline_nariz)

        partes_msg = [f"ângulo={baseline_angulo:.1f}°", f"a/b={baseline_razao:.3f}"]
        partes_ev = [f"{tipo} angulo={baseline_angulo:.2f} razao={baseline_razao:.4f} "
                     f"validos={len(amostras_angulo)}/{frames_lidos}"]
        if baseline_cb is not None:
            partes_msg.append(f"c/b={baseline_cb:.3f}")
            partes_ev.append(f"cb={baseline_cb:.4f}")
        if baseline_nariz is not None:
            partes_msg.append(f"nariz={baseline_nariz:.3f}")
            partes_ev.append(f"nariz={baseline_nariz:.4f}")
        msg = "Baseline calibrada: " + "  ".join(partes_msg)
        self.eventos.registrar(ORIGEM_POSTURA, "calibracao_ok", " ".join(partes_ev))
        with self.lock:
            fonte, video = self.estado["fonte"], self.estado["video"]
        self.mostrar_status(
            "CALIBRADO", msg, forcar=True,
            baseline_angulo=round(baseline_angulo, 2),
            baseline_razao=round(baseline_razao, 4),
            baseline_cb=round(baseline_cb, 4) if baseline_cb is not None else None,
            baseline_nariz=round(baseline_nariz, 4) if baseline_nariz is not None else None,
        )
        self._registrar_fim("calibracao", ok=True, msg=msg)
        self.log.registrar(
            data_hora=agora_iso(),
            fonte=fonte, video=video or "", status="CALIBRADO",
            baseline_angulo=baseline_angulo, baseline_razao=baseline_razao,
            baseline_cb=baseline_cb, baseline_nariz=baseline_nariz,
        )
        return ("ok", (baseline_angulo, baseline_razao, baseline_cb, baseline_nariz))

    def _gravar(self, cap, segundos):
        """
        Grava um vídeo de teste da webcam em videos/. Durante a gravação a
        análise de postura fica pausada (sobra CPU pro Pi gravar liso).
        Grava a imagem crua (sem espelhar): quando o vídeo for analisado, ele
        é espelhado igual à câmera ao vivo.
        """
        nome_base = datetime.now().strftime("gravacao_%Y%m%d_%H%M%S")

        # --- contagem: dá tempo de se ajeitar E mede o FPS real da câmera ---
        inicio_contagem = time.time()
        fim_contagem = inicio_contagem + CONTAGEM_GRAVACAO
        frames_contagem, ultimo_frame = 0, None
        while self.rodando and time.time() < fim_contagem:
            retorno, frame = cap.read()
            if retorno and frame is not None:
                frames_contagem += 1
                ultimo_frame = frame
                if self.preview:
                    self._mostrar_preview(cv2.flip(frame, 1), [("Gravacao comeca em breve", (0, 255, 255))])
            segundos_contagem = math.ceil(fim_contagem - time.time())
            self.mostrar_status(
                "GRAVACAO_CONTAGEM",
                f"Gravação começa em {max(segundos_contagem, 1)}s. "
                f"Fique na postura CORRETA nos primeiros {DURACAO_CALIBRACAO}s!",
                forcar=True,
            )

        if not self.rodando:
            return
        if ultimo_frame is None:
            msg = "Gravação falhou: a câmera não entregou imagem."
            self.mostrar_status("GRAVACAO_FALHOU", msg, forcar=True)
            self._registrar_fim("gravacao", ok=False, msg=msg, arquivo=None)
            return

        # FPS medido de verdade, pra o vídeo não sair acelerado nem em câmera lenta
        fps = frames_contagem / max(time.time() - inicio_contagem, 1e-6)
        fps = min(max(fps, 5.0), 60.0)
        altura, largura = ultimo_frame.shape[:2]

        nome = nome_base + ".mp4"
        caminho = os.path.join(DIR_VIDEOS, nome)
        escritor = cv2.VideoWriter(caminho, cv2.VideoWriter_fourcc(*"mp4v"), fps, (largura, altura))
        if not escritor.isOpened():  # sem codec mp4 nesse OpenCV: cai pro AVI/MJPG
            escritor.release()
            nome = nome_base + ".avi"
            caminho = os.path.join(DIR_VIDEOS, nome)
            escritor = cv2.VideoWriter(caminho, cv2.VideoWriter_fourcc(*"MJPG"), fps, (largura, altura))

        # --- gravação ---
        inicio = time.time()
        frames = 0
        while self.rodando and time.time() - inicio < segundos:
            retorno, frame = cap.read()
            if not retorno or frame is None:
                time.sleep(0.02)
                continue
            escritor.write(frame)
            frames += 1
            restante = math.ceil(segundos - (time.time() - inicio))
            self.mostrar_status("GRAVANDO", f"Gravando... {max(restante, 0)}s", forcar=True)
            if self.preview:
                self._mostrar_preview(cv2.flip(frame, 1), [(f"REC {max(restante, 0)}s", (0, 0, 255))])
        escritor.release()

        if frames == 0:
            try:
                os.remove(caminho)
            except OSError:
                pass
            msg = "Gravação falhou: nenhum frame gravado."
            self.mostrar_status("GRAVACAO_FALHOU", msg, forcar=True)
            self._registrar_fim("gravacao", ok=False, msg=msg, arquivo=None)
            return

        msg = f"Vídeo salvo: videos/{nome} ({frames} frames, {fps:.0f} fps)"
        self.mostrar_status("GRAVACAO_OK", msg, forcar=True)
        self._registrar_fim("gravacao", ok=True, msg=msg, arquivo=nome)

    @staticmethod
    def _desembalar_baseline(baseline):
        if len(baseline) == 2:
            return baseline[0], baseline[1], None, None
        return baseline[0], baseline[1], baseline[2], baseline[3]

    def _monitorar(self, cap, tipo, fps_video):
        """
        Laço de uma sessão. Estados:
          - sem baseline e sem pedido de calibrar → AGUARDANDO (não analisa nada)
          - calibrando
          - com baseline → monitorando a postura
        Devolve a próxima fonte quando chega um comando de troca ou a fonte acaba.
        """
        baseline = None
        if tipo == "live" and self._baseline_guardada:
            baseline = self._desembalar_baseline(self._baseline_guardada)
            with self.lock:
                self.estado["baseline_angulo"] = round(baseline[0], 2)
                self.estado["baseline_razao"] = round(baseline[1], 4)
                self.estado["baseline_cb"] = round(baseline[2], 4) if baseline[2] is not None else None
                self.estado["baseline_nariz"] = round(baseline[3], 4) if baseline[3] is not None else None
        self._baseline_guardada = None

        # vídeo calibra sozinho (com os primeiros segundos dele); ao vivo, só sob pedido
        precisa_calibrar = (tipo == "video") or self._recalibrar_pendente
        self._recalibrar_pendente = False

        if baseline:
            b_ang, b_raz, b_cb, b_nar = baseline
            avaliador = AvaliadorPostura(b_ang, b_raz, baseline_cb=b_cb, baseline_nariz=b_nar)
        else:
            avaliador = None
        falhas = 0
        fps = 0.0
        ultimo_frame_t = None

        while self.rodando:
            # --- calibração pedida ---
            if precisa_calibrar:
                precisa_calibrar = False
                resultado = self._calibrar(cap, tipo, fps_video)
                if resultado[0] == "trocar":
                    return resultado[1]
                if resultado[0] == "fim":
                    return ("live", None)
                if resultado[0] == "falhou":
                    if tipo == "video":
                        return ("live", None)
                    baseline = None  # ao vivo: volta a aguardar outro `postura recalibrar`
                    continue
                baseline = self._desembalar_baseline(resultado[1])
                b_ang, b_raz, b_cb, b_nar = baseline
                # média móvel e contador do zero
                avaliador = AvaliadorPostura(b_ang, b_raz, baseline_cb=b_cb, baseline_nariz=b_nar)
                ultimo_frame_t = None
                continue

            # --- comandos vindos do `postura` ---
            comando = self._pegar_comando()
            if comando:
                if comando[0] == "recalibrar":
                    precisa_calibrar = True
                    continue
                if comando[0] == "gravar":
                    self._gravar(cap, comando[1])
                    ultimo_frame_t = None
                    continue
                return comando  # ("live", None) ou ("video", arquivo): a próxima sessão aguarda

            # --- AGUARDANDO: câmera ligada, mas sem analisar nada ---
            if baseline is None:
                frame = self._ler_frame(cap)
                if frame is None:
                    falhas += 1
                    if falhas >= MAX_FALHAS_LEITURA:
                        print("Câmera parou de responder. Reabrindo...", flush=True)
                        return ("live", None)
                    time.sleep(0.05)
                    continue
                falhas = 0
                self.mostrar_status("AGUARDANDO_CALIBRACAO", TEXTO_AGUARDANDO, pontos_visiveis=None)
                self._mostrar_preview(frame, [("Aguardando calibracao", (255, 255, 255)),
                                              ("postura recalibrar  /  tecla r", (255, 255, 255))])
                time.sleep(0.1)  # sem inferência aqui: alivia a CPU enquanto espera
                continue

            baseline_angulo, baseline_razao, baseline_cb, baseline_nariz = baseline

            frame = self._ler_frame(cap)
            if frame is None:
                if tipo == "video":
                    print("Vídeo terminou. Voltando pra câmera ao vivo.", flush=True)
                    return ("live", None)
                falhas += 1
                if falhas >= MAX_FALHAS_LEITURA:
                    print("Câmera parou de responder. Reabrindo (mantendo a baseline)...", flush=True)
                    self._baseline_guardada = baseline  # mesma câmera, mesma pessoa
                    return ("live", None)
                time.sleep(0.05)
                continue
            falhas = 0

            # FPS (média exponencial, só informativo)
            agora = time.time()
            if ultimo_frame_t is not None and agora > ultimo_frame_t:
                fps_inst = 1.0 / (agora - ultimo_frame_t)
                fps = fps_inst if fps == 0 else 0.9 * fps + 0.1 * fps_inst
            ultimo_frame_t = agora

            _, _, pontos = self.detector.detectar_metricas_postura(frame, LIMIAR_CONFIANCA)
            if pontos is not None and self.preview:
                desenhar_pontos(frame, pontos)

            # Decisão (lógica pura das 4 medidas, ver postura_logica.py)
            cb_quadro = getattr(self.detector, "ultima_razao_cb", None) if pontos is not None else None
            nariz_quadro = getattr(self.detector, "ultima_altura_nariz", None) if pontos is not None else None
            resultado = avaliador.avaliar(pontos, razao_cb=cb_quadro, altura_nariz=nariz_quadro)
            status = resultado.status_exibido      # tela/socket: a decisão (T3)
            angulo, razao = resultado.angulo, resultado.razao
            desvio_angulo, queda_razao = resultado.desvio_angulo, resultado.queda_razao
            alta_cb, queda_nariz = resultado.alta_cb, resultado.queda_nariz
            if status == "SEM_USUARIO":
                status_texto, cor_alerta = "Procurando usuario...", (255, 255, 255)
            else:
                if desvio_angulo is None:   # perda tolerada no meio de uma sequência ruim
                    medidas = "(sem pontos neste quadro)"
                else:
                    partes = [f"ang {desvio_angulo:.1f}°", f"a/b {queda_razao * 100:.0f}%"]
                    if alta_cb is not None:
                        partes.append(f"c/b {alta_cb * 100:+.0f}%")
                    if queda_nariz is not None:
                        partes.append(f"nariz {queda_nariz:+.2f}")
                    medidas = "(" + " / ".join(partes) + ")"
                status_texto, cor_alerta = {
                    ALERTA: (f"ALERTA: POSTURA INCORRETA {medidas}", (0, 0, 255)),
                    ATENCAO: (f"ATENCAO... {medidas}", (0, 255, 255)),
                    CORRETA: (f"POSTURA CORRETA {medidas}", (0, 255, 0)),
                }[status]

            queda_pct = queda_razao * 100 if queda_razao is not None else None
            alta_cb_pct = alta_cb * 100 if alta_cb is not None else None
            self.mostrar_status(
                status, f"{status_texto} | {fps:.1f} fps",
                desvio_angulo=round(desvio_angulo, 1) if desvio_angulo is not None else None,
                queda_razao_pct=round(queda_pct, 1) if queda_pct is not None else None,
                alta_cb_pct=round(alta_cb_pct, 1) if alta_cb_pct is not None else None,
                queda_nariz=round(queda_nariz, 3) if queda_nariz is not None else None,
                fps=round(fps, 1), pontos_visiveis=self._visiveis(),
            )

            with self.lock:
                fonte, video = self.estado["fonte"], self.estado["video"]
            self.log.registrar(
                data_hora=agora_iso(),
                fonte=fonte, video=video or "",
                status=resultado.status,             # o que o quadro mostrou (SEM_USUARIO honesto)
                angulo=angulo, razao_pescoco=razao,
                desvio_angulo=desvio_angulo, queda_razao_pct=queda_pct,
                baseline_angulo=baseline_angulo, baseline_razao=baseline_razao,
                fps=fps,
                status_exibido=status, contador=avaliador.contador,
                perdidos_seguidos=avaliador.perdidos, ruins_medidos=avaliador.medidos,
                razao_cb=resultado.razao_cb, alta_cb_pct=alta_cb_pct,
                altura_nariz=resultado.altura_nariz, queda_nariz=queda_nariz,
                baseline_cb=baseline_cb, baseline_nariz=baseline_nariz,
            )

            self._mostrar_preview(frame, [(status_texto, cor_alerta)], pontos)

        return ("live", None)

    # ---------------- foto (T5) ----------------

    def _salvar_foto(self):
        """
        JPEG reduzido do último quadro, com os 3 pontos, as linhas orelha-ombro e
        ombro-ombro e o status. Ferramenta de desenvolvimento (ver a calibração/enquadramento
        por SSH sem `ssh -X`): só gera quando pedido, então não pesa no laço.
        """
        with self.lock:
            guardado = self._ultimo_quadro
            estado = dict(self.estado)
        if guardado is None:
            return None, "Ainda não há quadro da câmera (sem câmera ou iniciando)."
        frame, pontos, linhas = guardado
        imagem = frame.copy()
        if pontos is not None:
            desenhar_pontos(imagem, pontos)
        escala = FOTO_LARGURA / imagem.shape[1]
        imagem = cv2.resize(imagem, (FOTO_LARGURA, int(round(imagem.shape[0] * escala))))
        textos = list(linhas) or [estado.get("status", "")]
        if estado.get("desvio_angulo") is not None:
            textos.append(f"desvio {estado['desvio_angulo']} graus | queda {estado.get('queda_razao_pct')}%")
        if pontos is None:
            textos.append("sem os 3 pontos neste quadro")
        y = 18
        for texto in textos:
            texto = texto.encode("ascii", "replace").decode()   # Hershey não tem acento
            cv2.putText(imagem, texto, (6, y), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (0, 0, 0), 3, cv2.LINE_AA)
            cv2.putText(imagem, texto, (6, y), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (255, 255, 255), 1, cv2.LINE_AA)
            y += 16
        os.makedirs(DIR_FOTOS, exist_ok=True)
        caminho = os.path.join(DIR_FOTOS, "postura_foto.jpg")
        if not cv2.imwrite(caminho, imagem, [cv2.IMWRITE_JPEG_QUALITY, 80]):
            return None, f"Não consegui gravar {caminho}"
        return caminho, None

    # ---------------- comandos (socket) ----------------

    def _servidor_comandos(self):
        if FAMILIA_SOCKET == socket.AF_UNIX:
            try:
                os.remove(CAMINHO_SOCKET)
            except OSError:
                pass
        servidor = socket.socket(FAMILIA_SOCKET, socket.SOCK_STREAM)
        servidor.bind(CAMINHO_SOCKET)
        if FAMILIA_SOCKET == socket.AF_UNIX:
            os.chmod(CAMINHO_SOCKET, 0o600)  # só o próprio usuário manda comandos
        servidor.listen(4)
        servidor.settimeout(1.0)

        while self.rodando:
            try:
                conexao, _ = servidor.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conexao:
                try:
                    conexao.settimeout(2.0)
                    dados = b""
                    while not dados.endswith(b"\n") and len(dados) < 4096:
                        pedaco = conexao.recv(1024)
                        if not pedaco:
                            break
                        dados += pedaco
                    pedido = json.loads(dados.decode("utf-8") or "{}")
                    resposta = self._tratar_comando(pedido)
                except (OSError, ValueError) as erro:
                    resposta = {"ok": False, "erro": f"pedido inválido: {erro}"}
                try:
                    conexao.sendall((json.dumps(resposta, ensure_ascii=False) + "\n").encode("utf-8"))
                except OSError:
                    pass
        servidor.close()

    def _tratar_comando(self, pedido):
        acao = pedido.get("acao")
        with self.lock:
            status_atual = self.estado["status"]
            fonte_atual = self.estado["fonte"]
        ocupado = status_atual in ("CONTAGEM", "CALIBRANDO", "GRAVACAO_CONTAGEM", "GRAVANDO")

        if acao == "status":
            with self.lock:
                return {"ok": True, "estado": json.loads(json.dumps(self.estado))}
        if acao == "foto":
            caminho, erro = self._salvar_foto()
            if erro:
                return {"ok": False, "erro": erro}
            return {"ok": True, "msg": caminho, "arquivo": caminho}
        if acao == "live":
            self.comandos.put(("live", None))
            return {"ok": True, "msg": "Voltando pra câmera ao vivo. Depois rode: postura recalibrar"}
        if acao == "recalibrar":
            if ocupado:
                return {"ok": False, "erro": "Já tem uma calibração ou gravação em andamento. Espera terminar."}
            self.comandos.put(("recalibrar", None))
            if fonte_atual == "video":
                return {"ok": True, "msg": f"Recalibrando com os próximos {DURACAO_CALIBRACAO}s do vídeo."}
            return {"ok": True, "msg": f"Se ajeita! Contagem de {CONTAGEM_CALIBRACAO}s e depois {DURACAO_CALIBRACAO}s parado."}
        if acao == "video":
            nome = os.path.basename(str(pedido.get("arquivo", "")))
            if nome not in listar_videos():
                return {"ok": False, "erro": f"Vídeo '{nome}' não encontrado na pasta videos/."}
            self.comandos.put(("video", nome))
            return {"ok": True, "msg": f"Trocando pro vídeo '{nome}' (calibra com os primeiros {DURACAO_CALIBRACAO}s dele)."}
        if acao == "gravar":
            try:
                segundos = int(pedido.get("segundos"))
            except (TypeError, ValueError):
                return {"ok": False, "erro": "Informe a duração em segundos. Ex: postura gravar 30"}
            if not DURACAO_CALIBRACAO < segundos <= GRAVACAO_MAX_S:
                return {"ok": False, "erro": f"A duração tem que ser maior que {DURACAO_CALIBRACAO}s "
                                             f"(os primeiros {DURACAO_CALIBRACAO}s são a calibração) "
                                             f"e no máximo {GRAVACAO_MAX_S}s."}
            if status_atual == "PAUSADO":
                return {"ok": False, "erro": "A medição está pausada (câmera desligada). Antes: postura retomar"}
            if fonte_atual != "live" or status_atual == "SEM_CAMERA":
                return {"ok": False, "erro": "Só dá pra gravar com a câmera ao vivo funcionando (use: postura live)."}
            if ocupado:
                return {"ok": False, "erro": "Já tem uma calibração ou gravação em andamento. Espera terminar."}
            self.comandos.put(("gravar", segundos))
            return {"ok": True, "msg": f"Gravação de {segundos}s: contagem de {CONTAGEM_GRAVACAO}s pra se ajeitar."}
        if acao == "pausar":
            if status_atual == "PAUSADO":
                return {"ok": True, "msg": "A medição já está pausada. Pra voltar: postura retomar"}
            if ocupado:
                return {"ok": False, "erro": "Já tem uma calibração ou gravação em andamento. Espera terminar."}
            self.comandos.put(("pausar", None))
            return {"ok": True, "msg": "Pausando a medição (câmera desligada). Pra voltar: postura retomar"}
        if acao == "retomar":
            if status_atual != "PAUSADO":
                return {"ok": False, "erro": "A medição não está pausada."}
            self.comandos.put(("retomar", None))
            return {"ok": True, "msg": f"Retomando: contagem de {CONTAGEM_CALIBRACAO}s e recalibração."}
        return {"ok": False, "erro": f"comando desconhecido: {acao}"}


# =====================================================================

def outra_instancia_rodando():
    if FAMILIA_SOCKET == socket.AF_UNIX and not os.path.exists(CAMINHO_SOCKET):
        return False
    teste = socket.socket(FAMILIA_SOCKET, socket.SOCK_STREAM)
    teste.settimeout(1.0)
    try:
        teste.connect(CAMINHO_SOCKET)
        return True
    except OSError:
        return False  # socket velho de uma execução que caiu
    finally:
        teste.close()


def main():
    parser = argparse.ArgumentParser(description="Monitoramento de postura (TCC) - headless")
    parser.add_argument("--preview", action="store_true",
                        help="mostra a janela com o vídeo (precisa de tela ou ssh -X)")
    parser.add_argument("--video", metavar="ARQUIVO",
                        help="começa por um vídeo (nome em videos/ ou caminho) em vez da câmera")
    args = parser.parse_args()

    if outra_instancia_rodando():
        sys.exit("O monitor de postura já está rodando (provavelmente o serviço).\n"
                 "Pra rodar manual, pare ele antes com:  postura parar")

    video_inicial = None
    if args.video:
        if os.path.isfile(args.video):
            video_inicial = os.path.abspath(args.video)
        elif os.path.isfile(os.path.join(DIR_VIDEOS, args.video)):
            video_inicial = args.video
        else:
            sys.exit(f"Vídeo não encontrado: {args.video}")

    preview = args.preview
    # DISPLAY só existe no Linux; no Windows/macOS a janela abre direto.
    if preview and sys.platform.startswith("linux") and not os.environ.get("DISPLAY"):
        print("Aviso: --preview pedido, mas não há tela (DISPLAY vazio). Entre com `ssh -X`. "
              "Seguindo sem janela.", flush=True)
        preview = False

    os.makedirs(DIR_VIDEOS, exist_ok=True)
    print("\n=== MONITORAMENTO DE POSTURA (HEADLESS) ===", flush=True)
    print(f"Logs em: {DIR_LOGS}", flush=True)
    if preview:
        print("Janela: 'q' encerra, 'r' recalibra.", flush=True)

    monitor = MonitorPostura(preview=preview, video_inicial=video_inicial)
    monitor.eventos.servico_iniciou("postura")
    print(f"Eventos em {monitor.eventos.arquivo.pasta} | versão do código: {monitor.eventos.versao}",
          flush=True)

    def parar(_sinal, _quadro):
        monitor.rodando = False

    signal.signal(signal.SIGTERM, parar)  # systemctl stop
    signal.signal(signal.SIGINT, parar)   # Ctrl+C

    monitor.executar()


if __name__ == "__main__":
    main()
