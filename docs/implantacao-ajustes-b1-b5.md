# Print Fornece — Guia de implantação dos ajustes B1 a B5

## 1. Depois do deploy (obrigatório)

1. Rode as migrações (o `entrypoint` do Docker já faz `python manage.py migrate`). Todas são **aditivas**:

   | Migração | O que faz |
   |---|---|
   | `orders.0020_ready_notified` | Data, autor e canal do aviso de "pronto para retirada" (B2) |
   | `orders.0021_stage_history_meters` | Metros no histórico de etapas + índices por etapa/data e usuário/data (B5) |
   | `orders.0022_backfill_stage_history_meters` | Preenche os metros dos movimentos antigos com os metros **atuais** do pedido (valores antigos são aproximados) |
   | `business.0006_fiscal_nfse` | Seção "Nota fiscal (NFS-e)" das Configurações — vem **desligada** e em **homologação** (B1) |
   | `payments.0009_cliente_dados_nfse` | Razão social, inscrições e endereço do cliente (todos opcionais) (B1) |
   | `fiscal.0001_initial` | Tabelas `pf_fiscal_documents` e `pf_fiscal_events` (B1) |

2. **Nova dependência:** `lxml` (já está no `requirements.txt`; o build da imagem instala). Serve para montar o XML da NFS-e, fazer a canonicalização da assinatura e validar no XSD oficial.
3. **Pasta privada:** os PDF/XML da NFS-e ficam em `private_media/fiscal` (variável `FISCAL_MEDIA_ROOT`), fora de `/media/`. O `Dockerfile` já cria `/app/private_media`; mantenha essa pasta no volume persistente, junto dos backups.
4. **Cron opcional (recomendado):** a cada 5 minutos, consulta/reenvia NFS-e que ficaram com erro temporário. O `scripts/deploy_vps.py` já cadastra:
   ```
   */5 * * * * cd /var/www/print-fornece && docker compose exec -T app python manage.py consultar_nfse_pendentes >> /var/log/print-fornece-nfse.log 2>&1
   ```
5. **Não há webhook fiscal** (o Emissor Nacional não tem). Nada para cadastrar no gov.br além do certificado.

## 2. Configurações

| Onde | Campo | Padrão |
|---|---|---|
| *Configurações → Nota fiscal (NFS-e)* | NFS-e ativa (só mostra o botão; não emite sozinho) | **desligada** |
| | Ambiente | **Produção Restrita (testes, sem valor fiscal)** |
| | CNPJ do prestador, inscrição municipal, código IBGE (Natal = 2408102) | vazio, vazio, 2408102 |
| | Opção pelo Simples, regime de apuração no Simples, regime especial | ME/EPP, "tributos pelo SN", 0 |
| | Código de tributação nacional (cTribNac, 6 dígitos), municipal (3), NBS (9) | vazios — **contador** |
| | Alíquota do ISS, ISS retido, % aproximado de tributos do Simples | vazio, não, vazio — **contador** |
| | IBS/CBS (ligar + CST, cClassTrib, cIndOp) | desligado — **contador** |
| | Série e próximo número da DPS | 1 e 1 |
| | Descrição do serviço (`{pedido}`, `{cliente}`) | "Impressão DTF sob encomenda - Pedido #{pedido}" + lista dos itens |
| | Enviar a NFS-e ao cliente pelo WhatsApp quando autorizada | ligado |
| *Chaves de integração* (só desenvolvedores) | Certificado digital A1 (.pfx) + senha | não cadastrado |
| *Cadastro do cliente* | "Dados para a NFS-e": razão social, IE, IM, CEP, rua, número, complemento, bairro, cidade, UF, código IBGE | vazios (opcionais) |

**O que o contador precisa passar:** regime tributário (Simples ME/EPP?), código de tributação nacional do serviço de impressão DTF (LC 116, provavelmente item 13.05), código municipal e NBS se Natal exigir, alíquota de ISS, se há retenção, percentual aproximado de tributos do Simples e, se exigido, CST/cClassTrib/cIndOp do IBS/CBS. **Também precisa confirmar se as camisas podem entrar na NFS-e** (veja a seção 6).

## 3. Passo a passo para ligar a NFS-e em produção

1. **Certificado:** um desenvolvedor abre *Chaves de integração → NFS-e — Certificado digital A1*, envia o arquivo `.pfx` e a senha. A tela mostra só o titular e a validade. **O certificado fica no sistema, criptografado** (no Emissor Nacional não existe "painel do provedor" que assine pela empresa). Faltando 30 dias para vencer, aparece um aviso em *Configurações*.
2. **Dados fiscais:** em *Configurações → Nota fiscal (NFS-e)*, preencha os campos do contador. Deixe o ambiente em **Produção Restrita** e ligue "NFS-e ativa".
3. **Teste em Produção Restrita:** crie um pedido para um cliente cadastrado com CPF, avance de "Novo Pedido" e clique em **Emitir NFS-e** no card. A nota sai com a faixa "HOMOLOGAÇÃO — sem valor fiscal". Confira número, valor, descrição, PDF e XML. Teste também um cancelamento (como administrador).
4. Se a Sefin recusar, a mensagem aparece em português com o código (ex.: `E0312: Código de tributação inválido`). Corrija em *Configurações* ou no cadastro do cliente e clique em **Tentar de novo**.
5. **Produção:** quando tudo estiver certo, troque o ambiente para **Produção** e salve. Os documentos de homologação continuam visíveis e marcados como teste. Eles não contam como "nota já emitida" em produção.
6. Ajuste "próximo número da DPS" só se o contador pedir (por exemplo, para continuar uma numeração já usada no emissor web do gov.br com a mesma série).

## 4. Como testar cada item (computador e celular)

**B1. NFS-e**
1. Kanban: o botão **Emitir NFS-e** aparece em todas as colunas, **menos "Novo Pedido"**, e nunca em cancelado. Com "NFS-e ativa" desligada, o botão some.
2. O clique mostra a confirmação, por exemplo "Emitir NFS-e de R$ 150,00 para Fulano (CPF 529.\*\*\*.\*\*\*-25)?". Em pedido não pago, aparece também "Atenção: este pedido ainda não foi pago (falta R$ X)".
3. O card troca o botão pelo selo **NFS-e nº 123** (link para o PDF). Em outro computador o selo aparece em até 15 s.
4. Cliente sem cadastro ou sem CPF/CNPJ: aparece "Para emitir a NFS-e, cadastre o CPF/CNPJ do cliente." com o link para o cadastro. Nada é enviado ao governo.
5. Detalhe do pedido → seção **Nota fiscal (NFS-e)**: baixar PDF e XML, enviar ao cliente, consultar a situação, tentar de novo e cancelar (só administrador, com motivo de 15 a 255 caracteres).
6. Edite o valor do pedido depois da nota: aparece o aviso "O pedido foi alterado depois da NFS-e (nota R$ X, pedido R$ Y)" no detalhe, no formulário e no card.
7. Cancele um pedido que tem NFS-e autorizada: pede a senha de gerente, e o modal traz marcado "Cancelar a NFS-e também".
8. Sem internet ou com a Sefin fora do ar: o card muda de etapa normalmente e a nota fica "NFS-e com erro". `python manage.py consultar_nfse_pendentes` consulta a DPS antes de reenviar, então nunca sai nota duplicada.
9. O botão do recibo térmico continua **"Reimprimir nota"**, com o ícone de impressora. A NFS-e usa sempre a palavra "NFS-e" e o ícone de documento.

**B2. Avisar pedido pronto**
1. Card em "Em Produção" → **Avisar pronto** → confirmar. O card vai para "Pronto pra Retirada", a mensagem sai pelo WhatsApp do sistema e aparece o selo "Cliente avisado hh:mm".
2. Com o WhatsApp do sistema fora do ar, o card é movido mesmo assim. Aparece "Enviar pelo seu WhatsApp" e, depois, "Conseguiu enviar?", que registra o aviso como "WhatsApp do aparelho".
3. Em "Pronto", o card mostra "Não avisado" ou "Cliente avisado" (só o aviso de pronto; o aviso do orçamento não conta) e o botão "Avisar de novo".
4. Pedido com saldo: a mensagem inclui o aviso de valor pendente e o card mantém "Cobrar na Retirada".

**B3. Cancelamento**
1. Sem senha configurada: cancele um pedido em "Novo" só com o motivo (funciona). Um pedido em "Pré-Impressão" continua bloqueado com o aviso de definir a senha.
2. Cancele um pedido em "Aguardando pagamento" pelo botão **Cancelar** do card, só com o motivo.
3. Pedido em "Aguardando pagamento" que já recebeu entrada pede a senha. O atalho do card leva ao detalhe.
4. Abra o modal, confirme o pagamento em outra aba e volte: o sistema pede a senha e não cancela.
5. O histórico diz "cancelamento livre, antes do pagamento" ou "autorizado com a senha de gerente". Links de pagamento ativos são cancelados junto; se isso falhar, aparece um aviso.

**B4. Ranking de pedidos**
1. *Relatórios → Ranking da equipe* (administrador): já vem ordenado por quantidade; "Por volume (R$)" é opcional. Tem as colunas Entregues no período e Cancelados, e as exportações trazem as colunas novas.
2. Entre como funcionário: a aba "Ranking da equipe" mostra posição, quantidade de pedidos e metros, sem nenhum valor em R$ e sem exportação.

**B5. Metros por operador**
1. Como A, mova 2 pedidos (1,5 m e 3 m) para Pré-Impressão. Como B, mova os dois para Produção e um deles para Pronto. Volte um card e avance de novo.
2. *Relatórios → Metros por operador*: A = 4,5 m enviados para pré-impressão; B = 4,5 m para produção e 1,5 m finalizados, sem duplicar. Clique no nome para ver os pedidos.

Repita os testes no celular (≈ 375 px): os botões têm pelo menos 40 px e o modal ocupa a parte de baixo da tela.

## 5. Decisões tomadas (respostas do dono)

| Pergunta | Decisão |
|---|---|
| P1.1 Provedor | Emissor Nacional do gov.br, direto (sem Focus/Nuvem Fiscal etc.). Natal usa o Emissor Nacional desde 01/05/2026 |
| P1.2 Tipo | Só NFS-e. Camisas entram na descrição e no valor (**confirmar com o contador**) |
| P1.3 Quando | Só pelo botão no card/detalhe; colunas: todas menos "Novo Pedido" (constante `NFSE_BUTTON_STAGES`) |
| P1.4 Não pago | Pode emitir, com confirmação extra; o histórico registra "em aberto" |
| P1.5 Crédito/plano | Sempre o valor cheio (`total_amount`) |
| P1.6 Certificado | Fica no sistema (cofre criptografado), porque o Emissor Nacional exige a assinatura do nosso lado |
| P1.7 Sem CPF/CNPJ | Erro com link para o cadastro; nada é enviado |
| P1.8 WhatsApp | PDF enviado automaticamente quando autorizada; botão para reenviar; link `wa.me` com link público por token |
| P1.9 Relatório de notas | Depois (índices por situação/data já criados) |
| P1.10 "Reimprimir nota" | Mantido |
| P1.11 Edição após a nota | Só aviso |
| (sem resposta) Correção/garantia e valor zero | Não emitem NFS-e |
| (sem resposta) Quem emite | Administradores e atendimento; produção não emite; só administrador cancela |
| P2.1 / P2.2 | Botão só em "Em Produção" (e "Avisar de novo" em Pronto); atendimento pode usar |
| P3.1 a P3.5 | Senha se já entrou valor ou há NFS-e autorizada; atalho no card só em Novo/Aguardando; links de pagamento cancelados junto; estoque não é devolvido; qualquer funcionário pode cancelar livre |
| P4.1 a P4.3 | Ordem por quantidade; conta para o responsável; equipe vê sem R$ |
| P5.1 a P5.5 | "Finalizou" = Pronto; crédito do primeiro avanço; cancelados fora, correção à parte; metros gravados no movimento; ordem por metros finalizados |

## 6. Limitações conhecidas

- **Adaptador real ainda não testado na Produção Restrita do gov.br:** ele foi conferido contra o manual, o OpenAPI e os XSD oficiais, e testado com respostas simuladas. A primeira emissão real deve ser feita em homologação (seção 3).
- **PDF oficial (DANFSe):** o serviço do ADN foi suspenso pela NT 008/2026. O sistema tenta o oficial e, sem ele, gera um DANFSe simplificado com a chave de acesso para consulta pública.
- **Camisas na NFS-e:** camisa é mercadoria (ICMS) e pode não poder entrar numa nota de serviço. Se o contador disser que não pode, basta mudar `INCLUDE_PRODUCT_ITEMS = False` em `apps/fiscal/builder.py`: as camisas saem da descrição e do valor.
- **IBS/CBS:** vem desligado até o contador informar os códigos.
- **NFC-e/NF-e para camisas:** não implementado (fora do escopo pedido).
- **Histórico antigo de metros (B5):** os movimentos anteriores ao deploy usam os metros atuais do pedido.
- **Prazo de cancelamento da NFS-e:** depende do município. Fora do prazo, a tela mostra a recusa da Sefin e orienta procurar o contador.
