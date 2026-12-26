/* The extras of the owner's own workspace. Anywhere else (a shared page, an
   embedded chat, a guest) there is no provider, so apps add nothing. */
import { createContext, useContext } from 'react'
import { NO_EXTRAS } from '../../lib/appExtras.js'

export const AppExtrasContext = createContext(NO_EXTRAS)
export const useAppExtras = () => useContext(AppExtrasContext)
