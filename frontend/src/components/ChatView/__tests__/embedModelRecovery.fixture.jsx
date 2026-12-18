import { useEffect } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClientProvider } from '@tanstack/react-query'
import { queryClient } from '../../../queryClient.js'
import { beginEphemeralAuth } from '../../../api/client.js'
import { INIT } from '../../../lib/chatEmbed.js'
import ChatEmbed from '../../ChatEmbed/ChatEmbed.jsx'
import '../../../index.css'

beginEphemeralAuth()

function RetainedChat() {
  useEffect(() => {
    window.postMessage({
      type: INIT, chatId: 'retained', instanceId: 'embedded', picker: false,
      authorizationId: 'test-authorization', bootstrapCapability: 'x'.repeat(32),
    }, location.origin)
  }, [])
  return <ChatEmbed />
}

createRoot(document.getElementById('root')).render(
  <QueryClientProvider client={queryClient}><RetainedChat /></QueryClientProvider>,
)
