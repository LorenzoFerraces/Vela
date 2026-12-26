import { appBase } from './constants'
import { expect, test } from './fixtures'

test.describe('PR previews', () => {
  test('preview toggle is visible to the project owner', async ({
    instructorPage,
  }) => {
    await instructorPage.goto(`${appBase}/teams`)
    const section = instructorPage.locator('.webhook-settings')
    await expect(
      section.getByLabel('Preview deployments'),
    ).toBeVisible()
  })

  test('seeded preview renders its URL', async ({ instructorPage }) => {
    await instructorPage.goto(`${appBase}/teams`)
    await expect(
      instructorPage.getByText('https://pr-7-abc12345.preview.example.test/'),
    ).toBeVisible()
  })

  test('revoking a preview shows authoritative closed state after reload', async ({
    instructorPage,
  }) => {
    await instructorPage.goto(`${appBase}/teams`)
    const row = instructorPage.locator('tr', { hasText: '#7' })
    await expect(row.getByText('deployed')).toBeVisible()
    await row.getByRole('button', { name: 'Revoke' }).click()
    await expect(row.getByText('closed')).toBeVisible()
    await expect(row.getByRole('button', { name: 'Revoke' })).toHaveCount(0)
    await instructorPage.reload()
    await expect(
      instructorPage.locator('tr', { hasText: '#7' }).getByText('closed'),
    ).toBeVisible()
  })
})
