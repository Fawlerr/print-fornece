# Repaginada do frontend (30/11/2026)

Branch `feat/repaginada-frontend`, criada a partir de `feat/ajustes-b1-b5` (PR #2).

## 1. Cards do Kanban: visual aprovado pelo dono

O rebranding de 12–13/11 trocou as cores das etapas, colocou os títulos das colunas em maiúsculas (fonte condensada), o número do pedido em fonte monoespaçada e mostrou o "Mover para…" no computador. Tudo isso foi desfeito: o card e as colunas voltaram ao estado aprovado do commit `70e07e3`.

**Regra:** o visual do card fica em `static/css/kanban-card.css` (carregado por último) e nos estilos inline de `templates/production/_kanban_card.html`. **Não alterar sem pedido explícito do dono.** Outras folhas não devem estilizar `.order-card`, `.kanban-column`, `.kanban-title`, `.order-number` nem `.kanban-stage-button`.

Decisões do dono (30/11/2026):

| Pergunta | Resposta |
|---|---|
| P1. A mudança a desfazer era a de 12–13/11? | Sim |
| P2. Card no tema claro | Mesmas cores das etapas em versão clara |
| P3. Botões novos no card | Todos visíveis (sem menu "⋯") |
| P4. "Mover para…" | Só no celular |
| P5. Estado do menu lateral | Salvo no navegador (`localStorage`) |
| P6. Telas mais usadas no celular | Kanban, Detalhe do pedido, Chat |
| Deploy junto com o PR #2 | Sim, fora do horário da equipe |

## 2. Menu lateral recolhível

Arquivos: `static/js/sidebar.js`, `static/css/layout.css`, `templates/includes/sidebar.html`, script curto no `<head>` de `templates/base.html`.

| Tela | Comportamento |
|---|---|
| Computador (≥ 1024 px) | Três estados: **aberto**, **só ícones** (dica com o nome ao passar o mouse; contadores viram bolinha) e **escondido**. Botões no topo do menu («  e olho) e o ☰ do topo. `Ctrl + B` alterna aberto/só ícones (não dispara em campos de texto). |
| Tablet (769–1023 px) | Começa só com ícones; o ☰ abre o menu inteiro por cima do conteúdo. |
| Celular (≤ 768 px) | Gaveta por cima, fundo escurecido clicável, `Esc`, arrastar para a esquerda, foco preso dentro dela e rolagem do fundo travada. |

O estado fica em `localStorage["pf.sidebar"]` (`open` / `collapsed` / `hidden`) e é aplicado antes da primeira pintura como classe no `<html>` (`sidebar-collapsed`, `sidebar-hidden`), para a página não "pular". Transições de 180 ms, desligadas com `prefers-reduced-motion`.

## 3. Outras melhorias

- **Topo:** botões sem estilo inline; no celular Changelog, Reportar Bug, Ativar Push/Instalar e tema ficam no menu "⋯" (antes Changelog e Push sumiam). No computador o topo fica mais baixo depois de rolar.
- **Produção (em volta dos cards):** filtros recolhidos também no computador, com resumo dos ativos e "Limpar filtros"; rolagem horizontal com "snap"; no computador cada coluna rola sozinha com o título fixo. CSS em `static/css/pages/kanban.css`.
- **Detalhe do pedido:** ações do topo em grade no celular, resumo em 2 colunas, barra fixa de atalhos (Etapa, Pagamento, Conversa, Nota, Editar). CSS em `static/css/pages/order-detail.css`.
- **Tabelas no celular:** um padrão só: rolagem horizontal dentro do quadro com a primeira coluna fixa (em `components.css`).
- **Campos de valor:** teclado numérico no celular (`inputmode="decimal"`).
- **Service worker:** cache `print-fornece-v9` com os arquivos novos.

## 4. Organização do CSS (ordem de carregamento)

1. `style.css`, `overrides.css`, `django.css`, `print-fornece-updates.css` (legado, ainda ativo)
2. `tokens.css` (cores, fontes, espaços, temas)
3. `components.css` (botões, campos, tabelas, selos)
4. `layout.css` (menu lateral, topo)
5. `kanban-card.css` (visual aprovado do card; por último entre as folhas globais)
6. `pages/*.css` (por tela, via `{% block extra_head %}`)

**Pendente:** fundir/esvaziar as quatro folhas legadas (B.5 completo). Isso exige conferir as 87 telas uma a uma, então ficou para um PR separado, para não arriscar esta entrega.

## 5. Prints

`antes/` = código de `0aaac7b` (PR #2 sem a repaginada); `depois/` = esta branch. Mesmo banco de exemplo, tema escuro, 1280 px e 390 px.

## 6. Lighthouse

Não medido nesta entrega (o Lighthouse não está instalado no ambiente). Medir Kanban e login no celular e comparar com `docs/rebranding/README.md`. A repaginada acrescenta ~20 KB de CSS/JS sem compactar e nenhuma biblioteca.
