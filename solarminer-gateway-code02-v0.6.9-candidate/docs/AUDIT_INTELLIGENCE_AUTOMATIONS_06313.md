# Auditoria Intelligence e Automatismos — Gateway 0.6.313

Data: 2026-12-07. Base analisada: Gateway 0.6.312 e PWA 0.5.230; alterações deste candidato: Gateway 0.6.313 e PWA 0.5.231.

## Âmbito e limite da comparação

Foram comparados os comportamentos descritos nas documentações oficiais do Home Assistant, SmartThings, Apple Home, Google Home, Alexa e Tuya/Smart Life com o motor e editor existentes no SolarMiner. Isto é análise funcional de documentação e código próprio. Não é engenharia reversa de código proprietário, nem prova de que os algoritmos internos dessas plataformas são iguais aos nossos.

Os padrões compatíveis são: separar gatilhos de condições e ações; validar alvos e suporte antes de ativar; suportar execução manual independente de regras automáticas; registar o gatilho, as condições, o ramo e o resultado de cada execução; e não apresentar como local uma ação que dependa da nuvem. O motor SolarMiner já tinha regras persistentes locais, horários, nascer/pôr do sol, Tuya, meteorologia, condições compostas, janelas, sequências, limites de concorrência e histórico limitado.

## Defeitos concretos encontrados e correção

1. **Shelly não podia iniciar nem condicionar regras.** O Device Engine já recolhia estados Shelly e o editor já podia atuar sobre estes dispositivos, mas o catálogo de gatilhos só publicava Tuya e meteorologia. O avaliador também convertia estados Shelly no formato de componentes para uma lista vazia. O candidato agora anuncia campos escalares observados em amostra LAN recente nos formatos RPC Gen2 e arrays Gen1, valida `shelly_state`, conserva a estrutura de componentes e avalia condições/execuções pelo valor lido. A PWA guarda e reabre o tipo Shelly sem o converter em Tuya.
2. **Dados offline/desatualizados não podem iniciar uma regra.** O novo percurso exige os mesmos marcadores locais de integridade e atualidade usados pelo Device Engine. Ausência ou amostra inválida falha fechada; não há fallback para Cloud nem inferência de estado.

## Intelligence: capacidades e limites verificados

- As avaliações agendadas só recebem as ferramentas MCP de histórico temático e leitura da árvore-fonte instalada; não recebem ferramentas de sistema, shell ou escrita. A árvore permitida e a versão são verificadas pelo MCP.
- O orçamento da sessão agendada é deliberadamente limitado: uma chamada de histórico, uma listagem de código, duas leituras de ficheiro, resultados de ferramenta limitados a 4.000 caracteres e sessão a 6.000 caracteres. Assim o acesso é real e só de leitura, mas uma avaliação não lê “a integralidade do código”; só consegue inspecionar amostras selecionadas. O relatório tem de declarar esta limitação e não afirmar análise integral.
- A janela pedida pode chegar a sete dias, mas não recupera eventos que nunca foram persistidos. Fontes com limites de contagem/amostragem precisam manter indicadores de cobertura e truncagem para não parecerem completas.
- O MCP continua dependente de credencial de serviço e transporte TLS local. Um erro de autenticação, TLS ou serviço deve permanecer distinto de uma falha de ferramenta ou de dados incompletos.

## Limitações de automatismos mantidas explicitamente

- Presença/localização continua excluída conforme pedido anterior. Alarmes, serviços de emergência, assistentes de voz, cenas cloud e notificações push não têm neste Gateway uma fonte/provedor local que permita prometer execução real. O inbox local de notificações e um registo de execução não equivalem a push.
- A lista Shelly depende dos campos que o modelo/firmware realmente devolve pela integração local. A implementação não inventa estado nem assegura que todos os modelos tenham os mesmos componentes.
- Não foi validado um equipamento Shelly físico nesta máquina. A CI Linux e os testes de integração precisam confirmar o percurso HTTP/API e o empacotamento antes de qualquer release.

## Atualização e validação operacional

A validação do workflow de release anterior falhou por uma asserção de teste desatualizada que esperava um valor antigo de `TimeoutStartSec`; isso não prova uma falha de timeout em runtime. O código atual ainda usa download síncrono durante `POST /api/v1/system/update/check`, timeout de inatividade de socket de 60 segundos e prazo total de 16 minutos na PWA. Um bloqueio de rede sem bytes por mais de 60 segundos pode falhar a verificação; um download que exceda o prazo total da PWA pode deixar o resultado da chamada sem confirmação. Isso não foi reproduzido com um Gateway Debian 13 e continua como risco operacional separado, sem causa de produção confirmada.

## Testes deste candidato

- Motor de automatismos: 40 testes passaram em Python 3.12.
- PWA: 222 testes passaram em Node 24.
- MCP/Intelligence: 40 testes passaram em Node 24.
- `py_compile` de `user_automation.py` e `app.py`: passou.
- A suíte HTTP completa do Gateway não foi executada localmente em Windows porque `network_scanner` requer `fcntl`; deve ser validada no workflow Linux.
- Instalação e teste em Debian 13 real, em dispositivos Shelly/Tuya reais, e atualização remota pela PWA não foram realizados neste ambiente.

## Referências oficiais consultadas

- Home Assistant: https://www.home-assistant.io/docs/automation/trigger/ ; https://www.home-assistant.io/docs/automation/condition/ ; https://www.home-assistant.io/docs/automation/modes ; https://www.home-assistant.io/docs/automation/testing/.
- SmartThings: https://developer.smartthings.com/docs/automations/rules ; https://developer.smartthings.com/docs/automations/getting-started-with-automations/.
- Apple Home: https://support.apple.com/en-gb/guide/iphone/iph6d50ec543/27/ios/27.
- Google Home: https://support.google.com/googlehome/answer/15684394?hl=en-VC.
- Tuya: https://developer.tuya.com/en/docs/cloud/scene-linkage-rules?id=Kcp2l456jxtse.
