# NFS-e — Emissor Nacional (Sefin Nacional / ADN)

Conferido em 30/11/2026. Implementação: `apps/fiscal/` (adaptador em `apps/fiscal/providers/nfse_nacional.py`).

## Fontes usadas

| Fonte | O que confirmou |
|---|---|
| Manual dos Contribuintes, "Guia para utilização das API's do Emissor Público Nacional" (gov.br/nfse, documentação atual) | Rotas `POST /nfse`, `GET /nfse/{chaveAcesso}`, `GET`/`HEAD /dps/{id}`, `POST /nfse/{chaveAcesso}/eventos`; formação do identificador da DPS; consulta da DPS antes de reenviar |
| OpenAPI da Sefin Nacional (Produção Restrita), cópia conferida com certificado ICP-Brasil em 29/09/2026 pelo projeto `rodrigoma/spring-boot-nfse-starter` (os Swagger oficiais só abrem com certificado) | Nomes exatos dos campos JSON, códigos HTTP e formato dos erros |
| XSD oficiais do leiaute 1.01 (`DPS_v1.01.xsd`, `pedRegEvento_v1.01.xsd` e tipos), copiados em `apps/fiscal/xsd/1.01/` | Ordem e formato de cada elemento; a DPS e o pedido de cancelamento são validados contra eles antes de qualquer envio |
| Prefeitura de Natal / Decreto 13.712/2026 | Natal exige o Emissor Nacional para fatos geradores a partir de 01/05/2026 (o Portal Directa não emite mais) |

## Ambientes

| Ambiente no sistema | `tpAmb` | Sefin Nacional | DANFSe (ADN) |
|---|---|---|---|
| Produção Restrita (homologação) | 2 | `https://sefin.producaorestrita.nfse.gov.br/SefinNacional` | `https://adn.producaorestrita.nfse.gov.br/danfse/{chave}` |
| Produção | 1 | `https://sefin.nfse.gov.br/SefinNacional` | `https://adn.nfse.gov.br/danfse/{chave}` |

## Comunicação

- **TLS mútuo** com o certificado A1 (ICP-Brasil, "Autenticação Cliente"), HTTP/1.1, JSON em UTF-8.
- Documentos XML vão e voltam **compactados em GZip e codificados em Base64**.
- **Não há webhook.** A situação vem na resposta (emissão síncrona) ou numa consulta.

| Operação | Requisição | Resposta |
|---|---|---|
| Emitir | `POST /nfse` `{"dpsXmlGZipB64": "..."}` | `201` `{chaveAcesso, idDps, nfseXmlGZipB64, alertas[]}` · `400/403/500` `{idDPS, erros[{codigo, descricao, complemento}]}` |
| A DPS já virou nota? | `GET /dps/{id}` (id completo, com "DPS") | `200` `{chaveAcesso}` · `404` nenhuma NFS-e |
| Consultar NFS-e | `GET /nfse/{chaveAcesso}` | `200` `{nfseXmlGZipB64}` · `404` |
| Cancelar | `POST /nfse/{chaveAcesso}/eventos` `{"pedidoRegistroEventoXmlGZipB64": "..."}` | `201` `{eventoXmlGZipB64}` · `400` `{erro}` |
| PDF | ADN `GET /danfse/{chaveAcesso}` | PDF — **serviço suspenso pela NT 008/2026 (03/08/2026)**; sem ele o sistema gera um DANFSe simplificado (`apps/fiscal/danfse.py`) |

## XML

- Namespace padrão `http://www.sped.fazenda.gov.br/nfse`, **sem prefixos** (a Sefin rejeita prefixos — regra E1228), `versao="1.01"`.
- `infDPS/@Id` = `"DPS"` + município IBGE (7) + tipo de inscrição (1 = CPF, 2 = CNPJ) + inscrição (14) + série (5) + número (15) = 45 posições.
- `infPedReg/@Id` = `"PRE"` + chave de acesso (50) + `101101` (cancelamento).
- Assinatura **XMLDSig envelopada**: RSA-SHA256, digest SHA-256, C14N inclusiva, `Reference URI="#Id"`; a `Signature` fica irmã do `infDPS`/`infPedReg`, com o namespace do xmldsig como padrão. Implementada com `lxml` + `cryptography` (`apps/fiscal/nfse_xml.py`); o `signxml` foi descartado porque cria a `Signature` sem namespace nessa configuração.
- Cancelamento: `cMotivo` 1 (erro na emissão), 2 (serviço não prestado) ou 9 (outros); `xMotivo` de 15 a 255 caracteres. Erro `E1102` = já cancelada.

## Regras de segurança contra nota duplicada

1. Um documento "vivo" por pedido e ambiente (conferido com o pedido travado).
2. A referência interna é o próprio identificador da DPS (único no banco).
3. Depois de erro/timeout, **antes de reenviar** o sistema chama `GET /dps/{id}`; se a nota existe, só a registra.
4. O envio "aluga" o documento por 2 minutos; o comando `consultar_nfse_pendentes` pula documentos alugados.

## Pontos ainda a confirmar em Produção Restrita

- Mensagens exatas de rejeição do município de Natal (código de tributação, alíquota, IBS/CBS).
- Se o grupo **IBS/CBS** é obrigatório para a empresa (Simples Nacional) — vem desligado; ligue em *Configurações* quando o contador passar CST, cClassTrib e cIndOp.
- Se o ADN voltar a servir o PDF oficial, o sistema passa a usá-lo automaticamente.
