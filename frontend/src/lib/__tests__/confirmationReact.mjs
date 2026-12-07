// Confirmations drive the hook shim without mounting lazy child components.
export * from '../../components/ChatView/hooks/__tests__/react-hook-shim.mjs'
import React from 'react'
export const { lazy, Suspense } = React
