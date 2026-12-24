import React from 'react'
import type { ComponentProps, ReactElement } from 'react'
import type { Components } from 'react-markdown'
import type { WebSearchSource } from '../types.ts'
import { buildCitationUrlMap, citationIndexFromChildren } from './sourceCards.ts'

type CitationLinkProps = ComponentProps<'a'> & { node?: unknown }

/**
 * Componente `a` ciente das fontes para o parser Markdown existente.
 *
 * Só atua sobre links que o parser (react-markdown/remark) já reconheceu:
 * - conteúdo exatamente `n` (de `[n](url)`) com fonte canônica → o `href`
 *   inteiro do nó (inclusive URL com parênteses, que o parser entrega
 *   completa) é trocado pela URL canônica da fonte `n`, e o rótulo volta a
 *   ser desenhado como `[n]`;
 * - conteúdo `n` sem fonte correspondente → sem link, texto puro `[n]`;
 * - qualquer outro link → intacto.
 *
 * Código cercado, indentado ou inline nunca vira nó de link, então exemplos
 * `[1](url)` dentro de código e números comuns ficam intocados por
 * construção. Sem mapa de fontes, tudo passa como o componente padrão.
 *
 * Implementado com createElement (sem JSX) para os testes node poderem
 * renderizar o parser real sem transpilador.
 */
export function createCitationLinkComponent(
  sources?: WebSearchSource[] | null,
): NonNullable<Components['a']> {
  const byIndex = buildCitationUrlMap(sources)

  return function CitationLink({
    href,
    children,
    node: _node,
    title,
    ...props
  }: CitationLinkProps): ReactElement {
    const index = citationIndexFromChildren(children)
    const canonicalUrl = index === null ? undefined : byIndex.get(index)

    if (index !== null && byIndex.size > 0 && !canonicalUrl) {
      // Índice inválido: fica sem link, só o texto [n].
      return React.createElement(React.Fragment, null, `[${index}]`)
    }

    const resolvedHref = canonicalUrl ?? href
    const anchorProps: ComponentProps<'a'> = {
      ...props,
      href: resolvedHref,
      target: '_blank',
      rel: 'noopener noreferrer',
      className: props.className ?? 'markdown-link',
    }
    // Citação válida aponta só para a canônica: o título do link original
    // (dirigido à URL errada) não é mantido.
    if (!canonicalUrl && title !== undefined) {
      anchorProps.title = title
    }
    // O parser consome os colchetes da sintaxe [n](url); a citação é
    // desenhada de volta como [n] (válida: clicável; inválida: texto acima).
    return React.createElement('a', anchorProps, canonicalUrl ? `[${index}]` : children)
  }
}
