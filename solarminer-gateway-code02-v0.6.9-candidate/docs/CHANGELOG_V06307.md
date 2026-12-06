# Gateway 0.6.307

- Corrige a separação entre iniciadores, condições e validade das regras de automatização.
- Evita perder eventos agendados por atraso breve do ciclo de avaliação e impede duplicação através de IDs de ocorrência persistidos.
- Mantém a estabilidade `for_seconds` independente para cada iniciador e permite que regras mistas de horário e estado sejam avaliadas corretamente.
- Resolve ações `toggle` para um destino explícito antes de as colocar na fila, evitando inverter o estado em tentativas repetidas.
- Persiste atrasos entre ações sem bloquear trabalhadores e conserva resultados das ações concluídas para retoma segura.
- Expõe na API e na PWA o resultado recente da avaliação, motivo, confirmação por ação e falha identificada.
