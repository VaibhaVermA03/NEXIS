import { describe, expect, it } from 'vitest'
import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { anonymous, authed, CONFIG, err, mockFetch, renderApp, USER } from './utils'

const ON = { ...CONFIG, email_delivery_enabled: true }
const PROD_OFF = { ...CONFIG, environment: 'production' }
const VERIFIED = { ...USER, email_verified: true }
const TOKEN = 'a'.repeat(43)

describe('verify-email page', () => {
  it('verifies once (even if rendered twice) and offers sign-in when signed out', async () => {
    const f = mockFetch(anonymous({ 'POST /auth/verify-email': { message: 'Your email has been verified.', already_verified: false } }))
    renderApp(`/verify-email?token=${TOKEN}`)
    expect(await screen.findByText('Email verified')).toBeInTheDocument()
    expect(f.to('POST', '/auth/verify-email')).toHaveLength(1)
    expect(f.to('POST', '/auth/verify-email')[0].body).toEqual({ token: TOKEN })
    expect(screen.getByRole('link', { name: /^sign in$/i })).toHaveAttribute('href', '/login')
  })

  it('refreshes the signed-in user so the verified state shows up everywhere', async () => {
    let verified = false
    const f = mockFetch(authed({
      'GET /auth/me': () => ({ user: verified ? VERIFIED : USER, csrf_token: 'csrf-1' }),
      'POST /auth/verify-email': () => { verified = true; return { message: 'ok', already_verified: false } },
    }))
    renderApp(`/verify-email?token=${TOKEN}`)
    expect(await screen.findByText('Email verified')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: /go to dashboard/i })).toHaveAttribute('href', '/app/dashboard')
    await waitFor(() => expect(f.to('GET', '/auth/me').length).toBeGreaterThanOrEqual(2))
  })

  it('says so when the account was already verified', async () => {
    mockFetch(anonymous({ 'POST /auth/verify-email': { message: 'Your email is already verified.', already_verified: true } }))
    renderApp(`/verify-email?token=${TOKEN}`)
    expect(await screen.findByText('Already verified')).toBeInTheDocument()
  })

  it('shows the server error for an invalid or expired link and a way to get a new one', async () => {
    mockFetch(anonymous({ 'POST /auth/verify-email': err(400, 'invalid_verification_token', 'This verification link is invalid or has expired.') }))
    renderApp(`/verify-email?token=${TOKEN}`)
    expect(await screen.findByText('This verification link is invalid or has expired.')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: /sign in to request a new link/i })).toHaveAttribute('href', expect.stringContaining('/login?next='))
  })

  it('does not call the API when the token is missing', async () => {
    const f = mockFetch(anonymous())
    renderApp('/verify-email')
    expect(await screen.findByText(/missing its token/i)).toBeInTheDocument()
    expect(f.to('POST', '/auth/verify-email')).toHaveLength(0)
  })
})

describe('settings > security: email verification', () => {
  const base = { 'GET /users/me/sessions': [] }

  it('shows the verified status and no warning about missing email delivery', async () => {
    mockFetch(authed({ ...base, 'GET /auth/me': { user: VERIFIED, csrf_token: 'c' }, 'GET /auth/config': ON }))
    renderApp('/app/settings/security')
    expect(await screen.findByText('Verified')).toBeInTheDocument()
    expect(screen.queryByText(/email delivery is not configured/i)).toBeNull()
    expect(screen.queryByRole('button', { name: /send verification email/i })).toBeNull()
  })

  it('lets an unverified user request a verification email and then enforces a cooldown', async () => {
    const f = mockFetch(authed({ ...base, 'GET /auth/config': ON, 'POST /auth/resend-verification': { message: 'Verification email sent to alice@example.com. Check your inbox and spam folder.', already_verified: false } }))
    renderApp('/app/settings/security')
    expect(await screen.findByText('Not verified')).toBeInTheDocument()
    expect(screen.queryByText(/email delivery is not configured/i)).toBeNull()
    await userEvent.click(await screen.findByRole('button', { name: /send verification email/i }))
    expect(await screen.findByText(/verification email sent to alice@example.com/i)).toBeInTheDocument()
    expect(f.to('POST', '/auth/resend-verification')).toHaveLength(1)
    expect(await screen.findByRole('button', { name: /resend in \d+s/i })).toBeDisabled()
  })

  it('shows the server cooldown message when resending too soon', async () => {
    mockFetch(authed({ ...base, 'GET /auth/config': ON, 'POST /auth/resend-verification': err(429, 'resend_cooldown', 'A verification email was just sent. Please wait 42 seconds before requesting another.', { retry_after_seconds: 42 }) }))
    renderApp('/app/settings/security')
    await userEvent.click(await screen.findByRole('button', { name: /send verification email/i }))
    expect(await screen.findByText(/please wait 42 seconds/i)).toBeInTheDocument()
    expect(await screen.findByRole('button', { name: /resend in 4\ds/i })).toBeDisabled()
  })

  it('is honest in production when email delivery is not configured', async () => {
    mockFetch(authed({ ...base, 'GET /auth/config': PROD_OFF }))
    renderApp('/app/settings/security')
    expect(await screen.findByText(/email delivery is not configured on this server/i)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /send verification email/i })).toBeDisabled()
  })

  it('shows a clearly labelled development link when running without a provider', async () => {
    mockFetch(authed({ ...base, 'POST /auth/resend-verification': { message: 'Email delivery is not configured; use the development link below.', already_verified: false, dev_verify_link: 'http://localhost:5173/verify-email?token=abc' } }))
    renderApp('/app/settings/security')
    await userEvent.click(await screen.findByRole('button', { name: /send verification email/i }))
    expect(await screen.findByText('Development mode')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: /verify email/i })).toHaveAttribute('href', expect.stringContaining('token=abc'))
  })
})

describe('forgot / reset password pages with email delivery enabled', () => {
  it('tells the user to check their inbox', async () => {
    mockFetch(anonymous({ 'GET /auth/config': ON, 'POST /auth/forgot-password': { message: 'If an account exists for that email, we have sent a password reset link. It expires in 30 minutes.', dev_reset_link: null } }))
    renderApp('/forgot-password')
    await userEvent.type(await screen.findByLabelText('Email'), 'alice@example.com')
    await userEvent.click(screen.getByRole('button', { name: /send reset link/i }))
    expect(await screen.findByText('Check your inbox')).toBeInTheDocument()
    expect(screen.queryByText(/email delivery is not configured/i)).toBeNull()
    await userEvent.click(screen.getByRole('button', { name: /use a different email/i }))
    expect(await screen.findByRole('button', { name: /send reset link/i })).toBeInTheDocument()
  })

  it('offers a new link when the reset token is invalid or expired', async () => {
    mockFetch(anonymous({ 'POST /auth/reset-password': err(401, 'invalid_reset_token', 'Reset link is invalid or has expired') }))
    renderApp(`/reset-password?token=${TOKEN}`)
    await userEvent.type(await screen.findByLabelText('New password'), 'N3wPassword!!')
    await userEvent.type(screen.getByLabelText('Confirm new password'), 'N3wPassword!!')
    await userEvent.click(screen.getByRole('button', { name: /update password/i }))
    expect(await screen.findByText(/reset link is invalid or has expired/i)).toBeInTheDocument()
    expect(screen.getByRole('link', { name: /request a new link/i })).toHaveAttribute('href', '/forgot-password')
  })

  it('announces the verification email after sign-up when delivery is enabled', async () => {
    mockFetch(anonymous({ 'GET /auth/config': ON, 'POST /auth/signup': [201, { user: USER, csrf_token: 'c' }], 'GET /dashboard/summary': { period_days: 7, total_agents: 0, active_agents: 0, executions_in_period: 0, completed: 0, failed: 0, cancelled: 0, in_progress: 0, agent_usage: [], daily: [], recent_executions: [] } }))
    renderApp('/signup')
    await userEvent.type(await screen.findByLabelText('Full name'), 'Alice Tester')
    await userEvent.type(screen.getByLabelText('Email'), 'alice@example.com')
    await userEvent.type(screen.getByLabelText('Password'), 'Str0ngPassw0rd!')
    await userEvent.type(screen.getByLabelText('Confirm password'), 'Str0ngPassw0rd!')
    await waitFor(() => expect(screen.getByRole('button', { name: /create account/i })).toBeEnabled())
    await userEvent.click(screen.getByRole('button', { name: /create account/i }))
    expect(await screen.findByText('Verify your email')).toBeInTheDocument()
  })
})