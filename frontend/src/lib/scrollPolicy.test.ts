import assert from "node:assert/strict"
import test from "node:test"
import { streamScrollBehavior, streamScrollStep } from "./scrollPolicy.ts"

test("rolagem distribui uma linha por vários quadros sem ultrapassar o destino", () => {
  for (const hz of [60, 90, 120]) {
    let gap = 28
    for (let i = 0; i < hz / 4; i++) {
      const step = streamScrollStep(gap, 1000 / hz)
      if (i === 0) assert.ok(step > 0 && step < gap / 2)
      assert.ok(step >= 0 && step <= gap)
      gap -= step
    }
    assert.equal(gap, 0)
  }
})

test("stream usa auto para não animar a cada token", () => {
  assert.equal(streamScrollBehavior(true), "auto")
})

test("lista parada usa smooth", () => {
  assert.equal(streamScrollBehavior(false), "smooth")
})

import { readFileSync, readdirSync } from "node:fs"
import { fileURLToPath } from "node:url"
import { dirname, join } from "node:path"
import { spawnSync } from "node:child_process"

test("MessageBubble não assina o store inteiro", () => {
  const source = readFileSync(
    new URL("../components/MessageBubble.tsx", import.meta.url),
    "utf8",
  )
  assert.equal(source.includes("} = useStore()"), false)
  assert.equal(source.includes("s.setActiveArtifact"), true)
})

test("ChatWindow não assina streamingContent e o scroll do stream não é smooth", () => {
  const chat = readFileSync(
    new URL("../components/ChatWindow.tsx", import.meta.url),
    "utf8",
  )
  assert.equal(chat.includes("streamingContent"), false)

  const srcRoot = fileURLToPath(new URL("../", import.meta.url))
  const files = walkTs(srcRoot)
  const importers = files.filter((file) => {
    const source = readFileSync(file, "utf8")
    return source.split("\n").some((line) => line.includes("import") && line.includes("streamScrollBehavior"))
  })
  assert.ok(importers.length > 0)
  for (const file of importers) {
    const source = readFileSync(file, "utf8")
    assert.equal(
      source.includes("streamScrollBehavior("),
      true,
      `${file} importa streamScrollBehavior e não chama`,
    )
  }

  const streamFile = files.find((file) => {
    if (file.endsWith(".test.ts") || file.endsWith(".test.tsx")) return false
    return readFileSync(file, "utf8").includes("streamScrollBehavior(true)")
  })
  assert.ok(streamFile, "o scroll do stream tem de chamar streamScrollBehavior(true)")
  const streamSource = readFileSync(streamFile!, "utf8")
  assert.equal(streamSource.includes("behavior: 'smooth'"), false)
  assert.equal(streamSource.includes('behavior: "smooth"'), false)
})

test("efeito do stream lê a distância ao fundo (180) antes de scrollIntoView", () => {
  const srcRoot = fileURLToPath(new URL("../", import.meta.url))
  const streamFile = walkTs(srcRoot).find((file) => {
    if (file.endsWith(".test.ts") || file.endsWith(".test.tsx")) return false
    return readFileSync(file, "utf8").includes("streamScrollBehavior(true)")
  })
  assert.ok(streamFile, "o scroll do stream tem de chamar streamScrollBehavior(true)")
  const source = readFileSync(streamFile!, "utf8")
  const scrollAt = source.indexOf("scrollIntoView")
  assert.ok(scrollAt >= 0, `${streamFile} chama streamScrollBehavior(true) e não chama scrollIntoView`)
  const effectAt = source.lastIndexOf("useEffect", scrollAt)
  assert.ok(effectAt >= 0, "scrollIntoView fora de useEffect")
  const before = source.slice(effectAt, scrollAt)
  assert.match(before, /\b180\b/, "scrollIntoView roda sem ler 180 antes")
  const distAt = before.search(/scrollHeight\s*-\s*[\w.]+\.scrollTop\s*-\s*[\w.]+\.clientHeight/)
  assert.notEqual(distAt, -1, "scrollIntoView roda sem ler a distância ao fundo")
  const afterDist = before.slice(distAt)
  assert.match(
    afterDist,
    /\bif\s*\([^)]*\bisNearBottom\b/,
    "scrollIntoView roda sem a guarda de 180px",
  )
})

function walkTs(dir: string): string[] {
  const out: string[] = []
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    if (entry.name === "node_modules" || entry.name === "dist") continue
    const path = join(dir, entry.name)
    if (entry.isDirectory()) out.push(...walkTs(path))
    else if (entry.name.endsWith(".ts") || entry.name.endsWith(".tsx")) out.push(path)
  }
  return out
}

test("20 tokens e amostras multi-frame não aumentam commits do ChatWindow, renders das bolhas antigas nem re-renders de Markdown por status", () => {
  const frontend = dirname(fileURLToPath(new URL("../", import.meta.url)))
  const result = spawnSync(process.execPath, ["scripts/run-streaming-paint-probe.mjs"], {
    cwd: frontend,
    encoding: "utf8",
    timeout: 300000,
  })
  assert.equal(result.status, 0, result.stderr)
  const line = result.stdout.trim().split("\n").find((row) => row.startsWith("{"))
  assert.ok(line, result.stdout)
  const data = JSON.parse(line!) as {
    env: string
    commitsDuringTokens: number
    chatWindowCommitsDuringTokens: number
    chatWindowRendersDuringTokens: number
    chatWindowCommitsAfterMount: number
    bubblesAfterMount: number
    bubblesDuringTokens: number
    scenarios: Array<{
      name: string
      frames: number
      statusUpdates: number
      chatWindowCommits: number
      chatWindowRenders: number
      olderBubbleRenders: number
      markdownRendersTotal: number
      markdownRendersOnContent: number
      markdownRendersOnStatus: number
      adapterGetCalls: number
      adapterParseCallsTotal: number
      adapterParseCallsOnStatus: number
      finalVerified: boolean
    }>
    scrollPreservation: {
      autoFollowCallsNearBottom: number
      autoFollowAllAuto: boolean
      distanceAfterNearBottom: number
      scrollTopPreservedWhileUp: boolean
      scrollCallsWhileUp: number
      olderBubblesDuringScrollUp: number
      markdownRendersOnScrollUpEvent: number
      autoFollowResumedCalls: number
      distanceAfterResume: number
    }
    totals: {
      chatWindowCommits: number
      chatWindowRenders: number
      olderBubbleRenders: number
      markdownRendersOnStatus: number
      adapterGetCalls: number
      adapterParseCallsOnStatus: number
      allFinalVerified: boolean
    }
  }
  assert.equal(data.env, "development")
  assert.equal(data.bubblesAfterMount, 50)
  assert.equal(data.bubblesDuringTokens, 0)
  assert.equal(data.chatWindowRendersDuringTokens, 0)
  assert.ok(data.chatWindowCommitsAfterMount >= 1)
  assert.equal(data.chatWindowCommitsDuringTokens, 0)

  // Cenários multi-frame determinísticos (texto longo, código, think, nexus-ui)
  assert.deepEqual(
    data.scenarios.map((s) => s.name),
    ["long_text", "fenced_code", "reasoning_think", "nexus_ui"],
  )
  assert.equal(data.totals.chatWindowCommits, 0)
  assert.equal(data.totals.chatWindowRenders, 0)
  assert.equal(data.totals.olderBubbleRenders, 0)
  assert.equal(data.totals.markdownRendersOnStatus, 0)
  assert.equal(data.totals.adapterGetCalls, 0)
  assert.equal(data.totals.adapterParseCallsOnStatus, 0)
  assert.equal(data.totals.allFinalVerified, true)

  for (const scenario of data.scenarios) {
    assert.equal(scenario.olderBubbleRenders, 0, `${scenario.name} não deve re-renderizar bolhas antigas`)
    assert.equal(scenario.chatWindowCommits, 0, `${scenario.name} não deve commitar ChatWindow`)
    assert.equal(scenario.markdownRendersOnStatus, 0, `${scenario.name} não deve re-renderizar Markdown em updates de status`)
    assert.equal(scenario.adapterParseCallsOnStatus, 0, `${scenario.name} não deve re-parsear adapter em updates de status`)
    assert.ok(
      scenario.markdownRendersOnContent <= scenario.frames,
      `${scenario.name}: Markdown renderizou mais vezes (${scenario.markdownRendersOnContent}) que os frames de conteúdo (${scenario.frames})`,
    )
    assert.equal(scenario.finalVerified, true, `${scenario.name} deve preservar conteúdo final`)
  }

  // Preservação do scroll manual ao subir e retomada de auto-follow ao voltar ao fundo
  assert.equal(data.scrollPreservation.autoFollowCallsNearBottom, 5)
  assert.equal(data.scrollPreservation.autoFollowAllAuto, true)
  assert.equal(data.scrollPreservation.distanceAfterNearBottom, 0)
  assert.equal(data.scrollPreservation.scrollTopPreservedWhileUp, true)
  assert.equal(data.scrollPreservation.scrollCallsWhileUp, 0)
  assert.equal(data.scrollPreservation.olderBubblesDuringScrollUp, 0)
  assert.equal(data.scrollPreservation.markdownRendersOnScrollUpEvent, 0)
  assert.equal(data.scrollPreservation.autoFollowResumedCalls, 3)
  assert.equal(data.scrollPreservation.distanceAfterResume, 0)
})

test("depois do stream, copiar e substituir ou remover mensagem antiga usam o estado atual", () => {
  const frontend = dirname(fileURLToPath(new URL("../", import.meta.url)))
  const result = spawnSync(process.execPath, ["scripts/run-message-actions-after-stream.mjs"], {
    cwd: frontend,
    encoding: "utf8",
    timeout: 300000,
  })
  assert.equal(result.status, 0, result.stderr)
  const line = result.stdout.trim().split("\n").find((row) => row.startsWith("{"))
  assert.ok(line, result.stdout)
  const data = JSON.parse(line!) as {
    copyAfterStream: string
    copyAfterEdit: string
    visibleAfterEdit: boolean
    goneAfterDelete: boolean
    staleActionControls: string[]
  }
  assert.equal(data.copyAfterStream, "CONTEUDO-ANTIGO-42")
  assert.equal(data.visibleAfterEdit, true)
  assert.equal(data.copyAfterEdit, "CONTEUDO-EDITADO-99")
  assert.equal(data.goneAfterDelete, true)
  assert.deepEqual(
    data.staleActionControls,
    [],
    "editar, regenerar e excluir não existem na bolha; um controle novo precisa provar que lê a mensagem atual",
  )
})
