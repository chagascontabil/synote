# Agente local do Synote

Programa pequeno que fica na máquina onde o sistema emissor (ERP, PDV) grava os
XML e os envia ao Synote. É por ele que entram os XML completos das notas de
saída e das NFC-e. Ele **só lê** as pastas: nunca apaga, move ou altera os XML.

## 1. Instalar

1. Baixe o Python em <https://www.python.org/downloads/> (versão 3.9 ou mais nova).
   Na primeira tela do instalador, marque **Add python.exe to PATH**.
2. Crie a pasta `C:\SynoteAgente` e copie para ela o arquivo `synote_agente.py`.

Não é preciso instalar mais nada.

## 2. Configurar

No Synote, na tela **Integrações**, gere uma chave de API com a permissão
**Envio de XML** e escolha a **empresa** deste computador. Essa chave só envia: não
consegue consultar nem baixar notas. Depois, no Prompt de Comando:

```
cd C:\SynoteAgente
python synote_agente.py --configurar
```

Informe o endereço do Synote (precisa começar com `https://`), a chave e as
pastas onde o emissor grava os XML. Isso cria o `synote-agente.json`:

```json
{
  "servidor": "https://synote.seuescritorio.com.br",
  "api_key": "...",
  "pastas": ["C:/ERP/XML"],
  "intervalo_segundos": 60,
  "incluir_subpastas": true
}
```

Se editar o arquivo à mão, use `/` nos caminhos (ou `\\`), nunca `\` sozinha.
A chave fica nesse arquivo: não o copie para outras pessoas.

## 3. Testar

```
python synote_agente.py --uma-vez
```

O agente mostra quantos XML enviou e o que o Synote respondeu (novos, já
existentes, sem empresa, com erro). O mesmo texto vai para `synote-agente.log`,
na pasta do agente. Rodar de novo não duplica nada: o que já foi aceito fica
anotado em `synote-agente-estado.json`.

- **"sem empresa"**: o CNPJ do XML não está cadastrado no Synote. Cadastre a
  empresa e rode `python synote_agente.py --uma-vez --reenviar`.
- **Chave recusada**: gere outra chave no Synote e rode `--configurar` de novo.

## 4. Agendar no Windows

1. Abra o **Agendador de Tarefas** → **Criar Tarefa...**
2. Aba **Geral**: nome `Synote Agente`; marque **Executar estando o usuário
   conectado ou não**.
3. Aba **Disparadores** → **Novo...**: iniciar **Em um agendamento**,
   **Diariamente**; marque **Repetir a tarefa a cada 5 minutos**, por um período
   de **Indefinidamente**.
4. Aba **Ações** → **Novo...**:
   - Programa/script: `python`
   - Adicione argumentos: `synote_agente.py --uma-vez`
   - Iniciar em: `C:\SynoteAgente`
5. Aba **Configurações**: em "Se a tarefa já estiver em execução", escolha
   **Não iniciar uma nova instância**.

Use um usuário do Windows que enxergue as pastas dos XML (atenção a pastas de
rede). Se preferir deixar o agente sempre ligado, rode `python synote_agente.py`
sem `--uma-vez`: ele varre as pastas a cada `intervalo_segundos` e, se a
internet cair, tenta de novo sozinho (com espera crescente, até 15 minutos).

## Limites

- Só arquivos `.xml` de até 5 MB; arquivo gravado há menos de 5 segundos espera
  a próxima varredura.
- Envia em lotes de até 50 arquivos (8 MB) por vez.
- Outras opções: `python synote_agente.py --help`.
