import { useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { useForm } from 'react-hook-form'
import { zodResolver } from '@hookform/resolvers/zod'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { z } from 'zod'
import { Mail, ShieldCheck } from 'lucide-react'
import { useAuth } from '../app/AuthContext'
import { usersApi, authApi } from '../services/endpoints'
import { changePasswordSchema } from '../lib/schemas'
import { fieldErrors } from '../lib/api'
import { PageHeader } from '../components/layout/AppShell'
import { Button } from '../components/ui/Button'
import { Input, PasswordInput } from '../components/ui/Form'
import { Alert, Badge, TableSkeleton } from '../components/ui/Feedback'
import { Tabs } from '../components/ui/Data'
import { ConfirmDialog } from '../components/ui/Overlay'
import { useToast } from '../components/ui/Toast'
import { formatDate } from '../lib/utils'

const nameSchema = z.object({ full_name: z.string().trim().min(2, 'Enter your full name').max(120) })

function ProfileTab() {
  const { user, setUser } = useAuth(); const toast = useToast()
  const { register, handleSubmit, reset, setError, formState: { errors, isSubmitting, isDirty } } = useForm({ resolver: zodResolver(nameSchema), defaultValues: { full_name: user.full_name } })
  const submit = async (v) => {
    try { const u = await usersApi.update(v); setUser(u); reset({ full_name: u.full_name }); toast.success('Profile updated') } catch (e) { const fe = fieldErrors(e); if (fe.full_name) setError('full_name', { message: fe.full_name }); else toast.error(e.message) }
  }
  return (
    <form onSubmit={handleSubmit(submit)} noValidate className="card max-w-xl space-y-4 p-5" aria-label="Profile">
      <Input label="Full name" error={errors.full_name?.message} {...register('full_name')} />
      <Input label="Email" value={user.email} readOnly disabled hint="Email cannot be changed in this version." />
      <div className="flex flex-wrap gap-2 text-xs"><Badge tone={user.email_verified ? 'success' : 'neutral'}>{user.email_verified ? 'Email verified' : 'Email not verified'}</Badge>
        {user.providers.map((p) => <Badge key={p} tone="info">Linked: {p}</Badge>)}{user.has_password && <Badge>Password sign-in</Badge>}</div>
      <div className="flex justify-end"><Button type="submit" loading={isSubmitting} disabled={!isDirty}>Save changes</Button></div>
    </form>)
}

const RESEND_COOLDOWN_SECONDS = 60  // mirrors EMAIL_RESEND_COOLDOWN_SECONDS on the server (the server is the authority)

/** Real verification status + resend. Only mentions missing email delivery when the server says so. */
function EmailVerificationCard() {
  const { user, setUser } = useAuth(); const toast = useToast()
  const cfg = useQuery({ queryKey: ['auth-config'], queryFn: authApi.config })
  const [devLink, setDevLink] = useState(null)
  const [cooldown, setCooldown] = useState(0)
  useEffect(() => {
    if (cooldown <= 0) return undefined
    const t = setTimeout(() => setCooldown((c) => c - 1), 1000)
    return () => clearTimeout(t)
  }, [cooldown])
  const resend = useMutation({
    mutationFn: authApi.resendVerification,
    onSuccess: (d) => {
      if (d.already_verified) { setUser({ ...user, email_verified: true }); toast.info(d.message); return }
      setDevLink(d.dev_verify_link || null); setCooldown(RESEND_COOLDOWN_SECONDS)
      if (d.dev_verify_link) toast.info(d.message); else toast.success(d.message)
    },
    onError: (e) => { if (e.code === 'resend_cooldown') setCooldown(e.details?.retry_after_seconds || RESEND_COOLDOWN_SECONDS); toast.error(e.message) },
  })
  const delivery = cfg.data?.email_delivery_enabled
  const isProd = cfg.data?.environment === 'production'
  const unavailable = cfg.data && !delivery && isProd          // nothing can be sent at all
  return (
    <section className="card p-5" aria-label="Email verification">
      <div className="flex items-start gap-3">
        <span className={`mt-0.5 flex h-9 w-9 shrink-0 items-center justify-center rounded-lg ${user.email_verified ? 'bg-success/10 text-success' : 'bg-accent/10 text-accent'}`}>
          {user.email_verified ? <ShieldCheck className="h-5 w-5" aria-hidden="true" /> : <Mail className="h-5 w-5" aria-hidden="true" />}
        </span>
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="font-semibold">Email verification</h3>
            <Badge tone={user.email_verified ? 'success' : 'warning'}>{user.email_verified ? 'Verified' : 'Not verified'}</Badge>
          </div>
          {user.email_verified ? (
            <p className="mt-1 text-sm text-muted">{user.email} is confirmed. Password-reset emails go to this address.</p>
          ) : (
            <>
              <p className="mt-1 text-sm text-muted">Confirm <span className="break-all font-medium text-text">{user.email}</span> so you can recover your account if you forget your password. We will send a one-time link.</p>
              {cfg.data && !delivery && (
                <p className="mt-2 text-xs text-muted">{isProd ? 'Email delivery is not configured on this server, so verification emails cannot be sent yet.' : 'Email delivery is not configured here. A development link will be shown instead of sending an email.'}</p>
              )}
              <div className="mt-3">
                <Button size="sm" onClick={() => resend.mutate()} loading={resend.isPending} disabled={cooldown > 0 || unavailable || !cfg.data}>
                  {cooldown > 0 ? `Resend in ${cooldown}s` : 'Send verification email'}
                </Button>
              </div>
              {devLink && <Alert tone="warning" title="Development mode" className="mt-3">No email was sent. Open this one-time link to verify: <a className="link break-all" href={devLink}>Verify email</a></Alert>}
            </>
          )}
        </div>
      </div>
    </section>
  )
}

function SecurityTab() {
  const { user } = useAuth(); const toast = useToast(); const qc = useQueryClient(); const navigate = useNavigate()
  const { register, handleSubmit, reset, setError, formState: { errors, isSubmitting } } = useForm({ resolver: zodResolver(changePasswordSchema), defaultValues: { current_password: '', new_password: '', new_password_confirm: '' } })
  const sessions = useQuery({ queryKey: ['sessions'], queryFn: usersApi.sessions })
  const [confirm, setConfirm] = useState(false)
  const { logout } = useAuth()
  const revokeAll = useMutation({ mutationFn: usersApi.revokeSessions, onSuccess: async () => { toast.success('Signed out everywhere'); await logout().catch(() => {}); navigate('/login') }, onError: (e) => toast.error(e.message) })
  useEffect(() => { qc.invalidateQueries({ queryKey: ['sessions'] }) }, [qc])
  const submit = async (v) => {
    try { await authApi.changePassword(v); toast.success('Password changed. Other sessions were signed out.'); reset(); qc.invalidateQueries({ queryKey: ['sessions'] }) } catch (e) {
      const fe = fieldErrors(e); Object.entries(fe).forEach(([k, m]) => setError(k, { message: m })); if (!Object.keys(fe).length) setError('current_password', { message: e.message }) }
  }
  return (
    <div className="max-w-xl space-y-6">
      {user.has_password ? (
        <form onSubmit={handleSubmit(submit)} noValidate className="card space-y-4 p-5" aria-label="Change password"><h3 className="font-semibold">Change password</h3>
          <PasswordInput label="Current password" autoComplete="current-password" error={errors.current_password?.message} {...register('current_password')} />
          <PasswordInput label="New password" autoComplete="new-password" error={errors.new_password?.message} {...register('new_password')} />
          <PasswordInput label="Confirm new password" autoComplete="new-password" error={errors.new_password_confirm?.message} {...register('new_password_confirm')} />
          <div className="flex justify-end"><Button type="submit" loading={isSubmitting}>Update password</Button></div></form>
      ) : <Alert tone="info" title="No password set">You sign in with Google, so there is no password to change.</Alert>}
      <section className="card p-5" aria-label="Active sessions"><div className="flex items-center justify-between"><h3 className="font-semibold">Active sessions</h3><Button variant="danger-outline" size="sm" onClick={() => setConfirm(true)}>Sign out everywhere</Button></div>
        {sessions.isLoading ? <TableSkeleton rows={2} /> : (
          <ul className="mt-3 divide-y divide-border text-sm">{(sessions.data || []).map((s) => <li key={s.id} className="py-2.5"><p className="truncate">{s.user_agent || 'Unknown device'}</p><p className="text-xs text-muted">Signed in {formatDate(s.created_at)}</p></li>)}
            {!(sessions.data || []).length && <li className="py-3 text-muted">No active sessions.</li>}</ul>)}</section>
      <EmailVerificationCard />
      <ConfirmDialog open={confirm} onClose={() => setConfirm(false)} onConfirm={() => revokeAll.mutate()} loading={revokeAll.isPending} danger confirmLabel="Sign out everywhere" title="Sign out of all sessions?" message="You will be signed out on this device too and will need to sign in again." />
    </div>)
}

export default function SettingsPage({ tab = 'profile' }) {
  const navigate = useNavigate()
  return (
    <>
      <PageHeader title="Settings" description="Manage your profile and account security." />
      <Tabs value={tab} onChange={(t) => navigate(`/app/settings/${t}`)} tabs={[{ value: 'profile', label: 'Profile' }, { value: 'security', label: 'Security' }]} />
      <div className="mt-6">{tab === 'security' ? <SecurityTab /> : <ProfileTab />}</div>
    </>)
}