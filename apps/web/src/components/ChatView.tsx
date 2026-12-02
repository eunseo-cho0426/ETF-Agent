import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react'
import {
  deleteAllConversations,
  deleteConversation,
  getConversation,
  listConversations,
  streamChat,
  type Conversation,
  type Level,
} from '../lib/api'
import { LEVELS, getChatLevel, saveChatLevel } from '../lib/levels'
import { MessageView, type ChatMessage } from './MessageView'

const EXAMPLES = [
  'KODEX 200이랑 TIGER 미국배당다우존스 비교해줘',
  'TIGER 미국나스닥100 실부담비용 알려줘',
  '총보수랑 실부담비용 차이가 뭐야?',
]

let seq = 0
const nextKey = () => `m${++seq}`

/**
 * chooseLevel: 익명 모드처럼 프로필이 없을 때, 입력창 위 수준 버튼으로 고르고 질문마다 level을 보낸다.
 * false(local 로그인)면 버튼 없이 서버가 프로필 수준으로 답한다.
 */
export function ChatView({
  onAuthError,
  chooseLevel = false,
}: {
  onAuthError: () => void
  chooseLevel?: boolean
}) {
  const [level, setLevel] = useState<Level>(getChatLevel)
  const [conversations, setConversations] = useState<Conversation[]>([])
  const [conversationId, setConversationId] = useState<string | null>(null)
  const [messages, setMessages] = useState<ChatMessage[]>([])
  const [input, setInput] = useState('')
  const [busy, setBusy] = useState(false)
  const [sidebarOpen, setSidebarOpen] = useState(false)
  const bottomRef = useRef<HTMLDivElement>(null)
  const abortRef = useRef<AbortController | null>(null)
  // 화면에 보이는 대화가 바뀔 때마다 올린다. 늦게 도착한 '대화 열기' 응답이 현재 화면을 덮지 않게 한다.
  const viewSeq = useRef(0)

  const refreshConversations = useCallback(() => {
    listConversations()
      .then(setConversations)
      .catch((e) => {
        if (e?.status === 401) onAuthError()
      })
  }, [onAuthError])

  useEffect(() => {
    refreshConversations()
    return () => abortRef.current?.abort()
  }, [refreshConversations])

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: 'smooth', block: 'end' })
  }, [messages])

  async function openConversation(id: string) {
    setSidebarOpen(false)
    if (busy) return
    const seq = ++viewSeq.current
    let conv
    try {
      conv = await getConversation(id)
    } catch (e) {
      if ((e as { status?: number })?.status === 401) return onAuthError()
      if (seq === viewSeq.current) {
        window.alert(e instanceof Error ? e.message : '대화를 불러오지 못했습니다')
        refreshConversations()
      }
      return
    }
    if (seq !== viewSeq.current) return // 그 사이 다른 대화를 열었거나 질문을 보냈다
    setConversationId(id)
    setMessages(
      conv.messages.map((m) => ({
        key: m.id,
        role: m.role,
        content: m.content,
        sources: m.sources,
        messageId: m.role === 'assistant' ? m.id : null,
      })),
    )
  }

  function newConversation() {
    // 답변을 받는 중이면 그 스트림을 끊는다. 끊지 않으면 뒤늦게 온 done이 이전 대화로 되돌린다.
    // 서버는 끊긴 요청의 답변 작성을 멈추고 '중단됨'으로 기록한다.
    abortRef.current?.abort()
    viewSeq.current++
    setSidebarOpen(false)
    setConversationId(null)
    setMessages([])
  }

  async function removeConversation(c: Conversation) {
    if (busy || !window.confirm(`'${c.title}' 대화를 삭제할까요? 되돌릴 수 없습니다.`)) return
    try {
      await deleteConversation(c.id)
      if (c.id === conversationId) newConversation()
      refreshConversations()
    } catch (e) {
      if ((e as { status?: number })?.status === 401) onAuthError()
      else window.alert(e instanceof Error ? e.message : '삭제에 실패했습니다')
    }
  }

  async function removeAll() {
    if (busy || !window.confirm('모든 대화를 삭제할까요? 되돌릴 수 없습니다.')) return
    try {
      await deleteAllConversations()
      newConversation()
      refreshConversations()
    } catch (e) {
      if ((e as { status?: number })?.status === 401) onAuthError()
      else window.alert(e instanceof Error ? e.message : '삭제에 실패했습니다')
    }
  }

  const patch = (key: string, fn: (m: ChatMessage) => ChatMessage) =>
    setMessages((ms) => ms.map((m) => (m.key === key ? fn(m) : m)))

  async function ask(text: string) {
    const question = text.trim()
    if (!question || busy) return
    viewSeq.current++ // 불러오던 대화가 있어도 이 질문의 화면을 덮지 않는다
    setInput('')
    setBusy(true)
    const aKey = nextKey()
    setMessages((ms) => [
      ...ms,
      { key: nextKey(), role: 'user', content: question },
      {
        key: aKey,
        role: 'assistant',
        content: '',
        streaming: true,
        status: '질문을 보내는 중',
        startedAt: Date.now(),
      },
    ])
    const ctrl = new AbortController()
    abortRef.current = ctrl
    try {
      await streamChat(
        {
          message: question,
          conversation_id: conversationId,
          ...(chooseLevel ? { level } : {}),
        },
        {
          onStatus: (status) => patch(aKey, (m) => ({ ...m, status })),
          onToken: (t) => patch(aKey, (m) => ({ ...m, content: m.content + t })),
          onSources: (sources) => patch(aKey, (m) => ({ ...m, sources })),
          // done을 받기 전에 오류로 끝나도 다음 질문이 같은 대화에 이어지게 한다
          onConversation: (id) => {
            if (!ctrl.signal.aborted) setConversationId(id)
          },
          onDone: (d) => {
            if (ctrl.signal.aborted) return // 이미 다른 대화로 넘어갔다
            setConversationId(d.conversation_id)
            patch(aKey, (m) => ({ ...m, streaming: false, messageId: d.message_id }))
          },
        },
        ctrl.signal,
      )
      refreshConversations()
    } catch (e) {
      if (ctrl.signal.aborted) return refreshConversations() // 사용자가 새 대화로 넘어갔다
      const status = (e as { status?: number })?.status
      if (status === 401) return onAuthError()
      // 분당 상한(429): 보낸 질문을 입력창에 돌려놓아 안내한 시간 뒤 그대로 다시 보낼 수 있게 한다
      if (status === 429) setInput((cur) => cur || question)
      patch(aKey, (m) => ({
        ...m,
        streaming: false,
        error: e instanceof Error ? e.message : '요청 실패',
      }))
      refreshConversations() // 실패한 질문의 대화도 목록에 보이게 한다
    } finally {
      if (abortRef.current === ctrl) abortRef.current = null
      setBusy(false)
    }
  }

  function submit(e: FormEvent) {
    e.preventDefault()
    void ask(input)
  }

  return (
    <div className="chat-layout">
      <aside className={`sidebar ${sidebarOpen ? 'open' : ''}`}>
        <button type="button" className="new-chat" onClick={newConversation}>
          + 새 대화
        </button>
        <nav aria-label="대화 목록">
          {conversations.map((c) => (
            <div key={c.id} className={`conv-row ${c.id === conversationId ? 'active' : ''}`}>
              <button
                type="button"
                className="conv"
                onClick={() => void openConversation(c.id)}
                title={c.title}
              >
                {c.title}
              </button>
              <button
                type="button"
                className="conv-delete"
                onClick={() => void removeConversation(c)}
                aria-label={`'${c.title}' 대화 삭제`}
                title="대화 삭제"
              >
                ✕
              </button>
            </div>
          ))}
          {!conversations.length && <p className="muted small">아직 대화가 없습니다.</p>}
        </nav>
        {conversations.length > 0 && (
          <button
            type="button"
            className="ghost danger delete-all"
            onClick={() => void removeAll()}
          >
            대화 전체 삭제
          </button>
        )}
      </aside>
      {sidebarOpen && <div className="scrim" onClick={() => setSidebarOpen(false)} />}

      <section className="chat">
        <div className="chat-toolbar only-mobile">
          <button
            type="button"
            className="ghost"
            onClick={() => setSidebarOpen(true)}
            aria-label="대화 목록 열기"
          >
            ☰ 대화 목록
          </button>
        </div>

        <div className="messages">
          {!messages.length && (
            <div className="empty">
              <p>ETF 정보·개념을 물어보세요. 수치는 표에 적힌 기준일의 값입니다.</p>
              <div className="examples">
                {EXAMPLES.map((q) => (
                  <button type="button" key={q} className="chip" onClick={() => void ask(q)}>
                    {q}
                  </button>
                ))}
              </div>
            </div>
          )}
          {messages.map((m) => (
            <MessageView key={m.key} m={m} />
          ))}
          <div ref={bottomRef} />
        </div>

        {chooseLevel && (
          <div className="level-bar" role="radiogroup" aria-label="설명 수준">
            <span className="muted small">설명 수준</span>
            {LEVELS.map((l) => (
              <button
                type="button"
                key={l.value}
                role="radio"
                aria-checked={level === l.value}
                className={level === l.value ? 'tab on' : 'tab'}
                title={l.who}
                disabled={busy}
                onClick={() => {
                  setLevel(l.value)
                  saveChatLevel(l.value)
                }}
              >
                {l.label}
              </button>
            ))}
          </div>
        )}

        <form className={`composer ${busy ? 'busy' : ''}`} onSubmit={submit}>
          <textarea
            value={input}
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
                e.preventDefault()
                void ask(input)
              }
            }}
            placeholder={busy ? '답변을 기다리는 중이에요…' : '질문을 입력하세요'}
            disabled={busy}
            rows={1}
            maxLength={2000}
            aria-label="질문"
          />
          <button type="submit" className="send" disabled={busy || !input.trim()}>
            {busy ? (
              <>
                <span className="spinner light" aria-hidden /> 답변 중
              </>
            ) : (
              '보내기'
            )}
          </button>
        </form>
      </section>
    </div>
  )
}
