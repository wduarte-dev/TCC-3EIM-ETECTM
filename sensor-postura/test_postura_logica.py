"""
Testes da lógica pura da postura (não precisa de câmera, OpenCV nem MoveNet).

    python -m unittest -v        (de dentro da pasta sensor-postura/)

Pontos sintéticos em pixels: (x_orelha, y_orelha, x_ombro_esq, y_ombro_esq, x_ombro_dir, y_ombro_dir).
"""
import math
import random
import unittest
from collections import deque

import postura_logica as pl
from postura_config import (
    LIMIAR_DESVIO_ANGULO, LIMIAR_QUEDA_RAZAO, LIMIAR_ALTA_CB, LIMIAR_QUEDA_NARIZ,
    HISTORICO_TAMANHO, FRAMES_PARA_ALERTA,
    PERDAS_TOLERADAS, MINIMO_RUINS_MEDIDOS, QUADROS_PARA_SAIR_ALERTA,
)

# Postura de referência: orelha 100 px acima do ombro esquerdo, ombros a 200 px
RETO = (300, 100, 300, 200, 100, 200)          # ângulo 0°, razão 0,5
BASE = (0.0, 0.5)


def tombado(graus, raio=100):
    """Orelha girada `graus` pro lado, mesmo comprimento de pescoço."""
    r = math.radians(graus)
    return (300 + raio * math.sin(r), 200 - raio * math.cos(r), 300, 200, 100, 200)


def caido(fator):
    """Pescoço aparente encurtado (cabeça caindo pra frente): razão = 0,5 × fator."""
    return (300, 200 - 100 * fator, 300, 200, 100, 200)


# ---------------------------------------------------------------------------
# Cópia LITERAL do trecho antigo do postura_servico.py (commit 142d8e5, dentro de
# _monitorar), só trocando os cálculos que vinham do detector pelas mesmas funções.
# Serve de "antes": a lógica nova tem que dar o mesmo resultado quadro a quadro.
# ---------------------------------------------------------------------------
class ReferenciaAntiga:
    def __init__(self, baseline_angulo, baseline_razao):
        self.baseline_angulo, self.baseline_razao = baseline_angulo, baseline_razao
        self.contador_ma_postura = 0
        self.historico_angulos = deque(maxlen=HISTORICO_TAMANHO)
        self.historico_razoes = deque(maxlen=HISTORICO_TAMANHO)

    def passo(self, pontos):
        if pontos is None:
            angulo_bruto = razao_pescoco = None
        else:
            xo, yo, xe, ye, xd, yd = pontos
            angulo_bruto = pl.calcular_angulo_vertical(xo, yo, xe, ye)
            razao_pescoco = pl.calcular_razao_pescoco(xo, yo, xe, ye, xd, yd)
            if razao_pescoco is None:     # o detector antigo devolvia a razão None nesse caso
                angulo_bruto = None
        status = "SEM_USUARIO"
        angulo = razao = desvio_angulo = queda_razao = None
        if angulo_bruto is not None and razao_pescoco is not None:
            self.historico_angulos.append(angulo_bruto)
            self.historico_razoes.append(razao_pescoco)
            angulo = sum(self.historico_angulos) / len(self.historico_angulos)
            razao = sum(self.historico_razoes) / len(self.historico_razoes)
            desvio_angulo = abs(angulo - self.baseline_angulo)
            queda_razao = (self.baseline_razao - razao) / self.baseline_razao
            postura_ruim = desvio_angulo > LIMIAR_DESVIO_ANGULO or queda_razao > LIMIAR_QUEDA_RAZAO
            if postura_ruim:
                self.contador_ma_postura += 1
                if self.contador_ma_postura > FRAMES_PARA_ALERTA:
                    status = "ALERTA"
                else:
                    status = "ATENCAO"
            else:
                self.contador_ma_postura = max(0, self.contador_ma_postura - 1)
                status = "CORRETA"
        else:
            self.historico_angulos.clear()
            self.historico_razoes.clear()
        return (status, angulo, razao, desvio_angulo, queda_razao)


class TesteCalculos(unittest.TestCase):
    def test_angulo_reto_e_tombado(self):
        self.assertAlmostEqual(pl.calcular_angulo_vertical(300, 100, 300, 200), 0.0)
        xo, yo, *_ = tombado(30)
        self.assertAlmostEqual(pl.calcular_angulo_vertical(xo, yo, 300, 200), 30.0, places=6)
        xo, yo, *_ = tombado(-30)
        self.assertAlmostEqual(pl.calcular_angulo_vertical(xo, yo, 300, 200), 30.0, places=6)  # abs

    def test_angulo_com_dy_zero_e_zero(self):
        self.assertEqual(pl.calcular_angulo_vertical(400, 200, 300, 200), 0.0)

    def test_razao(self):
        self.assertAlmostEqual(pl.calcular_razao_pescoco(*RETO), 0.5)
        self.assertAlmostEqual(pl.calcular_razao_pescoco(*caido(0.8)), 0.4)

    def test_razao_nao_muda_com_a_distancia_da_camera(self):
        dobro = tuple(v * 2 for v in RETO)
        self.assertAlmostEqual(pl.calcular_razao_pescoco(*dobro), pl.calcular_razao_pescoco(*RETO))

    def test_ombros_coincidentes_sem_metrica(self):
        self.assertIsNone(pl.calcular_razao_pescoco(300, 100, 300, 200, 300, 200))
        self.assertEqual(pl.metricas((300, 100, 300, 200, 300, 200)), (None, None))
        self.assertEqual(pl.metricas(None), (None, None))

    def test_baseline(self):
        self.assertIsNone(pl.calcular_baseline([1, 2, 3, 4], [0.5] * 4))
        self.assertEqual(pl.calcular_baseline([1, 2, 3, 4, 5], [0.4, 0.5, 0.6, 0.5, 0.5]), (3.0, 0.5))


class TesteDecisao(unittest.TestCase):
    def test_limiares_sao_estritos(self):
        self.assertFalse(pl.postura_ruim(LIMIAR_DESVIO_ANGULO, 0.0))
        self.assertTrue(pl.postura_ruim(LIMIAR_DESVIO_ANGULO + 0.01, 0.0))
        self.assertFalse(pl.postura_ruim(0.0, LIMIAR_QUEDA_RAZAO))
        self.assertTrue(pl.postura_ruim(0.0, LIMIAR_QUEDA_RAZAO + 0.001))

    def test_razao_aumentando_nao_e_postura_ruim(self):
        self.assertFalse(pl.postura_ruim(0.0, -0.5))

    def test_postura_reta_e_correta(self):
        av = pl.AvaliadorPostura(*BASE)
        r = av.avaliar(RETO)
        self.assertEqual(r.status, pl.CORRETA)
        self.assertAlmostEqual(r.desvio_angulo, 0.0)
        self.assertAlmostEqual(r.queda_razao, 0.0)

    def test_sem_pontos_e_sem_usuario(self):
        self.assertEqual(pl.AvaliadorPostura(*BASE).avaliar(None).status, pl.SEM_USUARIO)

    def test_alerta_so_depois_de_k_quadros_ruins(self):
        av = pl.AvaliadorPostura(*BASE)
        estados = [av.avaliar(tombado(40)).status for _ in range(FRAMES_PARA_ALERTA + 1)]
        self.assertEqual(estados[:FRAMES_PARA_ALERTA], [pl.ATENCAO] * FRAMES_PARA_ALERTA)
        self.assertEqual(estados[-1], pl.ALERTA)       # quadro K+1 (contador > K)

    def test_queda_da_cabeca_tambem_alerta(self):
        av = pl.AvaliadorPostura(*BASE)
        for _ in range(FRAMES_PARA_ALERTA + 1):
            r = av.avaliar(caido(0.7))
        self.assertEqual(r.status, pl.ALERTA)
        self.assertAlmostEqual(r.queda_razao, 0.3)

    def test_correta_desconta_um_por_quadro(self):
        av = pl.AvaliadorPostura(*BASE, historico=1)
        for _ in range(10):
            av.avaliar(tombado(40))
        av.avaliar(RETO)
        self.assertEqual(av.contador, 9)

    def test_sem_usuario_limpa_a_media(self):
        av = pl.AvaliadorPostura(*BASE)
        for _ in range(10):
            av.avaliar(tombado(40))
        av.avaliar(None)
        r = av.avaliar(RETO)      # média recomeça do zero: só o quadro reto conta
        self.assertAlmostEqual(r.angulo, 0.0)

    def test_media_movel_de_5(self):
        av = pl.AvaliadorPostura(*BASE)
        for g in (10, 20, 30, 40, 50, 60):
            r = av.avaliar(tombado(g))
        self.assertAlmostEqual(r.angulo, 40.0, places=6)   # média de 20..60


class TesteEnquadramento(unittest.TestCase):
    def test_visivel_e_acima_do_limiar(self):
        v = pl.pontos_visiveis((0.9, 0.4, 0.1), 0.4)
        self.assertEqual(v, {"orelha": True, "ombro_orelha": False, "outro_ombro": False})

    def test_descreve_o_ponto_que_mais_faltou(self):
        texto = pl.descrever_falta({"orelha": 2, "ombro_orelha": 0, "outro_ombro": 40}, 50)
        self.assertEqual(texto, "outro ombro fora da imagem (40 de 50 quadros)")

    def test_empate_lista_os_dois(self):
        texto = pl.descrever_falta({"orelha": 30, "ombro_orelha": 30, "outro_ombro": 0}, 50)
        self.assertTrue(texto.startswith("orelha e ombro do lado da orelha"))

    def test_nada_faltou(self):
        self.assertIsNone(pl.descrever_falta({"orelha": 0, "ombro_orelha": 0, "outro_ombro": 0}, 50))
        self.assertIsNone(pl.descrever_falta({}, 0))


R, S, C = "R", "S", "C"     # quadro ruim medido, sem pontos, correto


def rodar(texto, **kw):
    """'R*5 S R*10' → lista de status exibidos (último = o que a tela mostra no fim)."""
    av = pl.AvaliadorPostura(*BASE, historico=1, **kw)
    saida = []
    for parte in texto.split():
        letra, _, vezes = parte.partition("*")
        quadro = {R: tombado(40), S: None, C: RETO}[letra]
        for _ in range(int(vezes or 1)):
            saida.append(av.avaliar(quadro))
    return av, saida


class TesteContadorDeAlerta(unittest.TestCase):
    """T3: perdas de detecção no meio de uma sequência ruim contam como indício."""

    def test_sem_perdas_continua_alertando_no_quadro_k_mais_1(self):
        K = FRAMES_PARA_ALERTA
        _, saida = rodar(f"R*{K + 1}")
        self.assertEqual(saida[K - 1].status_exibido, pl.ATENCAO)
        self.assertEqual(saida[K].status_exibido, pl.ALERTA)

    def test_perda_curta_no_meio_conta_e_tela_segue_na_decisao(self):
        K = FRAMES_PARA_ALERTA
        av, saida = rodar(f"R*5 S R*{K - 5}")
        self.assertEqual(saida[5].status, pl.SEM_USUARIO)          # CSV: dado honesto
        self.assertEqual(saida[5].status_exibido, pl.ATENCAO)       # tela: segue a sequência
        self.assertEqual(av.contador, K + 1)
        self.assertEqual(saida[-1].status_exibido, pl.ALERTA)       # 1 quadro antes que sem perdas

    def test_padrao_aviso_sem_aviso_sem_vira_alerta(self):
        _, saida = rodar("R S " * ((FRAMES_PARA_ALERTA + 2) // 2))   # contador passa de K
        self.assertEqual(saida[-1].status, pl.SEM_USUARIO)
        self.assertEqual(saida[-1].status_exibido, pl.ALERTA)

    def test_perda_longa_e_sem_usuario_e_zera(self):
        av, saida = rodar(f"R*10 S*{PERDAS_TOLERADAS + 1}")
        self.assertEqual(saida[-2].status_exibido, pl.ATENCAO)      # ainda tolerada
        self.assertEqual(saida[-1].status_exibido, pl.SEM_USUARIO)  # passou de N
        self.assertEqual((av.contador, av.perdidos, av.medidos), (0, 0, 0))

    def test_sem_sequencia_ruim_perda_nao_inicia_alerta(self):
        av, saida = rodar("C*3 S*20")
        self.assertTrue(all(a.status_exibido == pl.SEM_USUARIO for a in saida[3:]))
        self.assertEqual(av.contador, 0)

    def test_trava_alerta_nao_vem_majoritariamente_de_perdas(self):
        # M-1 ruins medidos, cada um seguido de N perdas; se ainda não passou de K, um quadro
        # correto zera as perdas seguidas (desconta 1) e vêm mais N perdas (+N-1 por bloco).
        # Contador passa de K, mas medidos < M.
        K, N, M = FRAMES_PARA_ALERTA, PERDAS_TOLERADAS, MINIMO_RUINS_MEDIDOS
        partes, contador = [f"R S*{N}"] * (M - 1), (M - 1) * (N + 1)
        while contador <= K:
            partes.append(f"C S*{N}")
            contador += N - 1
        av, saida = rodar(" ".join(partes), minimo_medidos=M)
        self.assertGreater(av.contador, FRAMES_PARA_ALERTA)
        self.assertLess(av.medidos, MINIMO_RUINS_MEDIDOS)
        self.assertEqual(saida[-1].status_exibido, pl.ATENCAO)

    def test_correta_desconta_e_zera_medidos_quando_contador_zera(self):
        av, _ = rodar("R*3 C*3")
        self.assertEqual((av.contador, av.medidos), (0, 0))
        av, _ = rodar("R*5 C")
        self.assertEqual((av.contador, av.medidos), (4, 5))

    def test_correta_zera_as_perdas_seguidas(self):
        av, _ = rodar("R*10 S*3 C S")
        self.assertEqual(av.perdidos, 1)


class TesteSaidaDoAlerta(unittest.TestCase):
    """20/11: ALERTA só sai com S quadros corretos seguidos; ao sair, o contador zera."""
    K, S = FRAMES_PARA_ALERTA, QUADROS_PARA_SAIR_ALERTA

    def test_fica_em_alerta_ate_s_quadros_bons_e_zera(self):
        av, saida = rodar(f"R*{self.K + 1} C*{self.S - 1}")
        self.assertEqual(saida[-1].status, pl.CORRETA)            # CSV: o quadro era bom
        self.assertEqual(saida[-1].status_exibido, pl.ALERTA)     # tela: ainda na saída
        r = av.avaliar(RETO)                                     # S-ésimo quadro bom
        self.assertEqual(r.status_exibido, pl.CORRETA)
        self.assertEqual((av.contador, av.medidos, av.em_alerta), (0, 0, False))
        self.assertEqual(av.avaliar(tombado(40)).status_exibido, pl.ATENCAO)  # recomeça do zero

    def test_ruim_no_meio_da_saida_reinicia(self):
        _, saida = rodar(f"R*{self.K + 1} C*{self.S - 1} R C*{self.S - 1}")
        self.assertEqual(saida[-1].status_exibido, pl.ALERTA)

    def test_perda_no_meio_da_saida_reinicia(self):
        av, saida = rodar(f"R*{self.K + 1} C*{self.S - 1} S C*{self.S - 1}")
        self.assertEqual(saida[-1].status_exibido, pl.ALERTA)
        self.assertEqual(av.avaliar(RETO).status_exibido, pl.CORRETA)

    def test_perda_longa_na_saida_e_sem_usuario(self):
        av, saida = rodar(f"R*{self.K + 1} S*{PERDAS_TOLERADAS + 1}")
        self.assertEqual(saida[-1].status_exibido, pl.SEM_USUARIO)
        self.assertFalse(av.em_alerta)

    def test_saida_desligada_e_instantanea(self):
        av, saida = rodar(f"R*{self.K + 1} C", quadros_para_sair=0)
        self.assertEqual(saida[-1].status_exibido, pl.CORRETA)
        self.assertEqual(av.contador, self.K)                     # só desconta 1 (antigo)


class TesteIgualAoCodigoAntigo(unittest.TestCase):
    """
    Prova do T1: SEM perdas de detecção e com a saída do ALERTA desligada
    (quadros_para_sair=0), a decisão é idêntica à do código antigo em sequências
    aleatórias longas. (Com perdas, o T3 muda de propósito; com a saída ligada, a
    janela de saída também: ver TesteSaidaDoAlerta.)
    """

    def _comparar(self, sequencia, baseline):
        antiga = ReferenciaAntiga(*baseline)
        nova = pl.AvaliadorPostura(*baseline, quadros_para_sair=0)   # saída antiga (instantânea)
        for i, pontos in enumerate(sequencia):
            esperado = antiga.passo(pontos)
            obtido = tuple(nova.avaliar(pontos))[:5]
            self.assertEqual(obtido, esperado, f"quadro {i}: {pontos}")
            self.assertEqual(nova.contador, antiga.contador_ma_postura, f"contador no quadro {i}")

    def test_sequencias_aleatorias(self):
        sorteio = random.Random(20261119)   # semente fixa: o teste é reproduzível
        for _ in range(200):
            baseline = (sorteio.uniform(0, 20), sorteio.uniform(0.3, 0.8))
            sequencia = []
            for _ in range(300):
                # pixels inteiros, como o detector entrega
                sequencia.append(tuple(int(sorteio.uniform(0, 640)) for _ in range(6)))
            self._comparar(sequencia, baseline)

    def test_sequencias_proximas_do_limiar(self):
        sorteio = random.Random(7)
        for _ in range(100):
            sequencia = [(tombado(sorteio.uniform(0, 25)) if sorteio.random() < 0.5 else caido(sorteio.uniform(0.75, 1.0)))
                         for _ in range(300)]
            self._comparar(sequencia, BASE)


class TesteQuatroMedidas(unittest.TestCase):
    """Regra das 4 medidas calibradas no estudo (n=35): 4,23° / 15,00% / 10,24% / 0,138."""

    def test_valores_dos_limiares_vigentes(self):
        self.assertAlmostEqual(LIMIAR_DESVIO_ANGULO, 4.23)
        self.assertAlmostEqual(LIMIAR_QUEDA_RAZAO, 0.15)
        self.assertAlmostEqual(LIMIAR_ALTA_CB, 0.1024)
        self.assertAlmostEqual(LIMIAR_QUEDA_NARIZ, 0.138)

    def test_calculo_razao_cb_e_invariancia_escala(self):
        # ombros 200 px (300,200)-(100,200); orelhas 100 px (250,120)-(150,120) → c/b = 0.5
        cb = pl.calcular_razao_cb(250, 120, 150, 120, 300, 200, 100, 200)
        self.assertAlmostEqual(cb, 0.5)
        cb_dobro = pl.calcular_razao_cb(500, 240, 300, 240, 600, 400, 200, 400)
        self.assertAlmostEqual(cb_dobro, 0.5)
        self.assertIsNone(pl.calcular_razao_cb(250, 120, 150, 120, 300, 200, 300, 200))

    def test_calculo_altura_nariz_e_invariancia_escala(self):
        # ombros y médio = 200, b = 200; nariz em y = 100 → n = (200 - 100)/200 = 0.5
        n = pl.calcular_altura_nariz(200, 100, 300, 200, 100, 200)
        self.assertAlmostEqual(n, 0.5)
        # dobra tudo: distância à câmera cancela
        n_dobro = pl.calcular_altura_nariz(400, 200, 600, 400, 200, 400)
        self.assertAlmostEqual(n_dobro, 0.5)
        # ombros inclinados: usa média de y_ombro_esq e y_ombro_dir
        n_incl = pl.calcular_altura_nariz(200, 110, 300, 190, 100, 210)
        b_incl = math.hypot(200, 20)
        self.assertAlmostEqual(n_incl, (200 - 110) / b_incl)
        # nariz abaixo dos ombros → n negativo
        self.assertLess(pl.calcular_altura_nariz(200, 240, 300, 200, 100, 200), 0.0)
        self.assertIsNone(pl.calcular_altura_nariz(200, 100, 300, 200, 300, 200))

    def test_limiares_estritos_das_4_medidas(self):
        self.assertFalse(pl.postura_ruim(0.0, 0.0, alta_cb=LIMIAR_ALTA_CB, queda_nariz=0.0))
        self.assertTrue(pl.postura_ruim(0.0, 0.0, alta_cb=LIMIAR_ALTA_CB + 1e-4, queda_nariz=0.0))
        self.assertFalse(pl.postura_ruim(0.0, 0.0, alta_cb=0.0, queda_nariz=LIMIAR_QUEDA_NARIZ))
        self.assertTrue(pl.postura_ruim(0.0, 0.0, alta_cb=0.0, queda_nariz=LIMIAR_QUEDA_NARIZ + 1e-4))

    def test_direcao_cb_e_nariz(self):
        # c/b caindo (negativo) não alerta; nariz subindo (queda negativa) não alerta
        self.assertFalse(pl.postura_ruim(0.0, 0.0, alta_cb=-0.30, queda_nariz=-0.30))

    def test_cb_sozinho_dispara_alerta_no_avaliador(self):
        # Ângulo e a/b perfeitos (RETO), apenas c/b subindo +15% (> 10,24%)
        av = pl.AvaliadorPostura(*BASE, baseline_cb=0.50, baseline_nariz=0.60)
        for _ in range(FRAMES_PARA_ALERTA + 1):
            r = av.avaliar(RETO, razao_cb=0.575, altura_nariz=0.60)
        self.assertEqual(r.status, pl.ALERTA)
        self.assertAlmostEqual(r.alta_cb, 0.15)
        self.assertAlmostEqual(r.queda_nariz, 0.0)

    def test_nariz_sozinho_dispara_alerta_no_avaliador(self):
        # Ângulo, a/b e c/b perfeitos, apenas nariz caindo 0,15 (> 0,138)
        av = pl.AvaliadorPostura(*BASE, baseline_cb=0.50, baseline_nariz=0.60)
        for _ in range(FRAMES_PARA_ALERTA + 1):
            r = av.avaliar(RETO, razao_cb=0.50, altura_nariz=0.45)
        self.assertEqual(r.status, pl.ALERTA)
        self.assertAlmostEqual(r.queda_nariz, 0.15)
        self.assertAlmostEqual(r.alta_cb, 0.0)

    def test_degradacao_segura_sem_cb_ou_sem_nariz(self):
        # Sem baseline de c/b e nariz: não quebra e ignora as medidas sem baseline
        av = pl.AvaliadorPostura(*BASE)
        r = av.avaliar(RETO, razao_cb=0.90, altura_nariz=0.10)
        self.assertEqual(r.status, pl.CORRETA)
        self.assertIsNone(r.alta_cb)
        self.assertIsNone(r.queda_nariz)

        # Com baseline de c/b e nariz, mas quadro sem outra orelha/nariz: avalia só ângulo e a/b
        av2 = pl.AvaliadorPostura(*BASE, baseline_cb=0.50, baseline_nariz=0.60, historico=1)
        r2 = av2.avaliar(RETO, razao_cb=None, altura_nariz=None)
        self.assertEqual(r2.status, pl.CORRETA)
        self.assertIsNone(r2.razao_cb)
        self.assertIsNone(r2.altura_nariz)
        r3 = av2.avaliar(tombado(5.0), razao_cb=None, altura_nariz=None)   # 5° > 4,23°
        self.assertEqual(r3.status, pl.ATENCAO)

    def test_media_movel_de_cb_e_nariz_limpa_quando_ponto_some(self):
        av = pl.AvaliadorPostura(*BASE, baseline_cb=0.50, baseline_nariz=0.60, historico=3)
        av.avaliar(RETO, razao_cb=0.50, altura_nariz=0.60)
        av.avaliar(RETO, razao_cb=0.60, altura_nariz=0.50)
        r = av.avaliar(RETO, razao_cb=0.70, altura_nariz=0.40)
        self.assertAlmostEqual(r.razao_cb, 0.60)
        self.assertAlmostEqual(r.altura_nariz, 0.50)
        # Sumiu c/b e nariz neste quadro → limpa histórico deles
        av.avaliar(RETO, razao_cb=None, altura_nariz=None)
        r2 = av.avaliar(RETO, razao_cb=0.50, altura_nariz=0.60)
        self.assertAlmostEqual(r2.razao_cb, 0.50)
        self.assertAlmostEqual(r2.altura_nariz, 0.60)

    def test_media_amostras(self):
        self.assertIsNone(pl.media_amostras([0.5] * 4))
        self.assertAlmostEqual(pl.media_amostras([0.4, 0.5, 0.6, 0.5, 0.5]), 0.5)

    def test_edge_baseline_cb_zero_nao_divide_por_zero(self):
        av = pl.AvaliadorPostura(*BASE, baseline_cb=0.0, baseline_nariz=0.5)
        r = av.avaliar(RETO, razao_cb=0.5, altura_nariz=0.5)
        self.assertEqual(r.status, pl.CORRETA)
        self.assertIsNone(r.alta_cb)

    def test_edge_baseline_nariz_zero_ou_negativo_funciona(self):
        # Câmera muito abaixo: nariz já começa abaixo da linha dos ombros (n0 = -0.1)
        av = pl.AvaliadorPostura(*BASE, baseline_nariz=-0.10, historico=1)
        r_ok = av.avaliar(RETO, altura_nariz=-0.20)   # queda = 0.10 <= 0.138
        self.assertEqual(r_ok.status, pl.CORRETA)
        self.assertAlmostEqual(r_ok.queda_nariz, 0.10)
        r_ruim = av.avaliar(RETO, altura_nariz=-0.25) # queda = 0.15 > 0.138
        self.assertEqual(r_ruim.status, pl.ATENCAO)
        self.assertAlmostEqual(r_ruim.queda_nariz, 0.15)

    def test_edge_orelhas_coincidentes_cb_zero_nao_dispara(self):
        cb = pl.calcular_razao_cb(200, 120, 200, 120, 300, 200, 100, 200)
        self.assertEqual(cb, 0.0)
        av = pl.AvaliadorPostura(*BASE, baseline_cb=0.50, historico=1)
        r = av.avaliar(RETO, razao_cb=cb)
        self.assertEqual(r.status, pl.CORRETA)
        self.assertAlmostEqual(r.alta_cb, -1.0)

    def test_edge_perda_dos_3_pontos_e_zerar_limpam_buffers_cb_e_nariz(self):
        av = pl.AvaliadorPostura(*BASE, baseline_cb=0.50, baseline_nariz=0.60, historico=5)
        for _ in range(5):
            av.avaliar(RETO, razao_cb=0.80, altura_nariz=0.20)   # ambos bem ruins
        av.avaliar(None)   # perda dos 3 pontos obrigatórios limpa TODOS os buffers
        r = av.avaliar(RETO, razao_cb=0.50, altura_nariz=0.60)
        self.assertAlmostEqual(r.razao_cb, 0.50)
        self.assertAlmostEqual(r.altura_nariz, 0.60)
        self.assertEqual(r.status, pl.CORRETA)

        # zerar() também limpa _cbs e _narizes
        av.avaliar(RETO, razao_cb=0.90, altura_nariz=0.10)
        av.zerar()
        r2 = av.avaliar(RETO, razao_cb=0.50, altura_nariz=0.60)
        self.assertAlmostEqual(r2.razao_cb, 0.50)
        self.assertAlmostEqual(r2.altura_nariz, 0.60)

    def test_edge_t3_e_histerese_saida_com_cb_e_nariz(self):
        K, S = FRAMES_PARA_ALERTA, QUADROS_PARA_SAIR_ALERTA
        av = pl.AvaliadorPostura(*BASE, baseline_cb=0.50, baseline_nariz=0.60, historico=1)
        # Entra em ALERTA só por c/b (+20%), com 2 perdas curtas no meio (T3)
        for _ in range(K - 1):
            av.avaliar(RETO, razao_cb=0.60, altura_nariz=0.60)
        self.assertEqual(av.avaliar(None).status_exibido, pl.ATENCAO)
        self.assertEqual(av.avaliar(None).status_exibido, pl.ALERTA)   # contador = K+1, medidos = K-1 >= M
        # Recuperando: S-1 bons ainda fica em ALERTA
        for _ in range(S - 1):
            r = av.avaliar(RETO, razao_cb=0.50, altura_nariz=0.60)
            self.assertEqual(r.status, pl.CORRETA)
            self.assertEqual(r.status_exibido, pl.ALERTA)
        # Nariz cai no meio da janela de saída → reinicia contagem de saída
        r_nariz = av.avaliar(RETO, razao_cb=0.50, altura_nariz=0.40)
        self.assertEqual(r_nariz.status_exibido, pl.ALERTA)
        self.assertEqual(av.bons_seguidos, 0)
        # Agora S quadros bons seguidos saem do ALERTA e zeram tudo
        for _ in range(S - 1):
            self.assertEqual(av.avaliar(RETO, razao_cb=0.50, altura_nariz=0.60).status_exibido, pl.ALERTA)
        r_fim = av.avaliar(RETO, razao_cb=0.50, altura_nariz=0.60)
        self.assertEqual(r_fim.status_exibido, pl.CORRETA)
        self.assertEqual((av.contador, av.medidos, av.em_alerta), (0, 0, False))


if __name__ == "__main__":
    unittest.main()
