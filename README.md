# TCC-3EIM-ETECTM

TCC de Técnico em Eletrônica na Escola Técnica Estadual Takashi Morita (3º EIM).

**Sistema de monitoramento de home office** num Raspberry Pi 3B, sem tela, teclado nem mouse:
o usuário vê tudo num display (OLED 128×64 ou LCD 16×2 HD44780) e usa 3 botões.

| Pasta | O que é | Estado |
|---|---|---|
| [`sensor-postura/`](sensor-postura/) | Postura pela webcam (MoveNet, regra das 4 medidas calibradas em n=35): serviço do systemd + comando `postura` | Em uso |
| [`pomodoro/`](pomodoro/) | Timer pomodoro no display (OLED / LCD 16×2), 3 botões (B1 menu postura/Wi-Fi/pausa, B2 pomodoro, B3 desligar) + comandos `pomodoro` e `wifi` | Em uso |
| [`registro/`](registro/) | Logs do Pi em `~/tcc-logs`: saúde (serviço `tcc-saude`, desde o boot), eventos (pomodoro, postura, sistema), rotação de 7 dias e versão do código | Em uso |
| [`coleta/`](coleta/) | Programa de coleta do estudo de validação dos limiares (n=35 em 23/11 e 27/11, roda no notebook) | Concluído |

Cada pasta tem o seu README com instalação, uso, testes e limitações.

**Ambiente do Pi:** Raspberry Pi OS 64-bit, Python 3.11 compilado com venv em `~/venv-tcc`,
acesso só por SSH. O código também roda no Windows/notebook pra desenvolvimento (sem o hardware).
