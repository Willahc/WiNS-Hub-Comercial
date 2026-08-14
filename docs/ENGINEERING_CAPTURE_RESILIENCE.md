# ARQUITETURA DE RESILIÊNCIA E FAIL-SOFT — CAPTADOR DE ENGENHARIA

**Serviço Systemd:** `winshub-engineering-capture.service`  
**Timer:** `winshub-engineering-capture.timer` (01:00 BRT / 04:00 UTC)  
**Versão do Pipeline:** `engineering-capture-v1.0.0`  
**Data da Implementação:** 2026-08-14  

---

## 1. Visão Geral e Motivação

O pipeline diário de captação de engenharia (`engineering_capture.runner`) integra múltiplas fontes públicas externas (ex: PNCP, ObrasGov) para ingestão e classificação de obras de engenharia civil e industrial no banco PostgreSQL `wins_agro`.

APIs governamentais externas frequentemente sofrem de indisponibilidades temporárias, rate limits (HTTP 429) e timeouts de rede. O pipeline foi arquitetado sob o princípio **fail-soft com isolamento estrito por fonte**, garantindo que a falha transitória de uma fonte individual não aborte as demais fontes, não invalide as transações persistidas e não marque o serviço systemd como `failed` quando há persistência válida e banco íntegro.

---

## 2. Classificação de Erros

O pipeline distingue três categorias operacionais de erro:

### A. `ERRO_TRANSITORIO_FONTE`
* **Exemplos:** Timeout de socket/HTTP, reset de conexão TCP, 502/503/504 Bad Gateway, rate limit HTTP 429, falha temporária de resolução DNS.
* **Comportamento:**
  1. Executa retry automático com backoff exponencial e jitter (até 3 tentativas).
  2. Caso esgotadas as tentativas, lança `TransientSourceError`.
  3. O runner isola o erro, registra a auditoria da fonte como `FAILED` em `engenharia.engineering_capture_source_runs`, loga warning conciso (sem stack trace desnecessário) e prossegue para a próxima fonte.
  4. Não aborta o runner.

### B. `ERRO_PERMANENTE_FONTE`
* **Exemplos:** Erro 4xx do cliente (400 Bad Request, 401 Unauthorized, 403 Forbidden, 404 Not Found), payload JSON estruturalmente incompatível persistente.
* **Comportamento:**
  1. Não realiza retry inútil (fail-fast imediato).
  2. Lança `PermanentSourceError`.
  3. Registra falha da fonte na auditoria e continua a execução das demais fontes.

### C. `ERRO_CRITICO`
* **Exemplos:** Falha de conectividade ou indisponibilidade do banco PostgreSQL, erro de commit/integridade no banco, contenção de lock irrecuperável.
* **Comportamento:**
  1. Aborta a execução do runner.
  2. Registra log de erro crítico e encerra com exit code 1.

---

## 3. Retries, Backoff e Timeouts

* **Número Máximo de Tentativas:** 3 tentativas por requisição/fonte.
* **Política de Backoff:** Delays nominais de `[2.0s, 5.0s, 10.0s]` acrescidos de jitter aleatório (`±0.3s`) para evitar rajadas sincronizadas.
* **Timeouts Controlados:**
  - `PncpCivilSource`: 25 segundos
  - `ObrasGovSource`: 30 segundos

---

## 4. Semântica de Resultados e Exit Codes

Ao final da execução de todas as fontes, o runner calcula o resultado agregado:

| Resultado | Condição | Status no DB | Exit Code | Impacto no Systemd |
|---|---|---|:---:|---|
| **`SUCESSO_TOTAL`** | 100% das fontes concluíram com sucesso | `SUCCESS` | `0` | `Active: inactive (dead) - Deactivated successfully` |
| **`SUCESSO_PARCIAL`** | $\ge 1$ fonte com sucesso e $\ge 1$ fonte com falha, banco íntegro | `PARTIAL_SUCCESS` | `0` | `Active: inactive (dead) - Deactivated successfully` |
| **`FALHA_CRITICA`** | 0 fontes concluíram OU erro de banco/transação | `FAILED` / `BLOCKED_DISK` | `1` | `Active: failed - Triggering OnFailure=` |
| **`LOCK_OCUPADO`** | Advisory lock PostgreSQL ou flock ocupado por outro processo | `SKIPPED_LOCKED` | `75` | Execução ignorada com segurança |

---

## 5. Resumo Operacional (Run Summary)

Toda execução imprime e loga um resumo estruturado no formato:

```text
============================================================
RUN SUMMARY
run_id=3cc45ee4-6e3f-4bdb-a014-c8fd73e5d0ee
resultado=SUCESSO_PARCIAL (status_db=PARTIAL_SUCCESS)
fontes_total=2
fontes_sucesso=1
fontes_falha=1
capturas=138
inserts=35
updates=1
duplicidades=12
falhas_transitorias=1
falhas_permanentes=0
falhas_criticas=0
exit_code=0
============================================================
```

---

## 6. Auditoria de Banco de Dados

* **Tabela Geral:** `engenharia.engineering_capture_runs`
  - `run_id`, `started_at`, `finished_at`, `status`, `sources_success`, `sources_failed`, `captured_count`, `inserted_count`, `updated_count`, `duplicate_count`, `error_summary`.
* **Tabela por Fonte:** `engenharia.engineering_capture_source_runs`
  - `run_id`, `source`, `started_at`, `finished_at`, `status`, `captured_count`, `inserted_count`, `updated_count`, `retry_count`, `error_summary`, `checkpoint`.

---

## 7. Idempotência e Deduplicação

* As obras são deduplicadas através do `engineering_idempotency_key` e do `engineering_content_hash`.
* Re-execuções ou retries sobre a mesma janela de datas não geram registros duplicados no PostgreSQL (`Outcome.SEM_ALTERACAO`).

---

## 8. Troubleshooting e Comandos Úteis

* **Verificar Status do Timer:**
  ```bash
  systemctl status winshub-engineering-capture.timer
  ```
* **Verificar Último Log do Serviço:**
  ```bash
  journalctl -u winshub-engineering-capture.service -n 50 --no-pager
  ```
* **Consultar Execuções no PostgreSQL:**
  ```sql
  SELECT run_id, started_at, finished_at, status, sources_success, sources_failed, captured_count, inserted_count, error_summary 
  FROM engenharia.engineering_capture_runs 
  ORDER BY started_at DESC LIMIT 5;
  ```
* **Executar Testes Unitários:**
  ```bash
  cd /root/wins_hub_unificado && python3 -m unittest app/tests/test_engineering_capture.py
  ```
