# User Password & Creation API Contract

## 1. Supported Endpoints by Role

| Role | Primary Endpoint | Notes |
| :--- | :--- | :--- |
| `admin`, `student`, `exam_admin`, `institute_admin`, `super_admin` | `POST /api/auth/users/` | Generic admin user creation (`UserCreationSerializer`). Auto-generates `username` from `email` when omitted, links `UserInstituteMembership`, records `student_onboarding` billing for students. |
| `admin` (Center Admin with `center.admins` binding) | `POST /api/timetable/superadmin/admins/create/` | Timetable center-admin creation (`name`, `center_id` or `center_name`). |
| `teacher` | `POST /api/timetable/superadmin/teachers/create/` | Sets `teacher_code`, `teacher_employee_id`, `teacher_subjects`. |
| `staff` | `POST /api/timetable/superadmin/staff/create/` | Sets center/institute staff association. |
| Public self-registration (`student` only) | `POST /api/auth/register/` | `password` and `password_confirm` remain **strictly required**. |

---

## 2. Request Fields (`POST /api/auth/users/` & Timetable Create Endpoints)

### Optional Password Contract (All Admin-Created Endpoints)
- `password` (`string`, optional):
  - **Manual password:** provide a valid non-empty string. Never trimmed or transformed. Validated via Django `validate_password()`.
  - **System-generated password:** omit both `password` and `password_confirm`, or send both as `""` / `null`.
- `password_confirm` (`string`, optional):
  - If provided alongside `password`, must match `password` exactly.
  - Omitted `password_confirm` is accepted for backward-compatible legacy clients.
  - Confirmation-only (`password` omitted/empty, `password_confirm` non-empty) is rejected with HTTP `400`.

### Sanitized Request Examples

**Manual Password (`POST /api/auth/users/`):**
```json
{
  "email": "student1@example.com",
  "first_name": "Asha",
  "last_name": "Rao",
  "role": "student",
  "phone": "9876543210",
  "center_id": "<center-uuid>",
  "password": "<manual-password>",
  "password_confirm": "<manual-password>"
}
```

**System-Generated Password (`POST /api/timetable/superadmin/teachers/create/`):**
```json
{
  "name": "Vikram Sen",
  "email": "vikram@example.com",
  "phone_number": "9876543210",
  "center_id": "<center-uuid>",
  "subjects": "Physics"
}
```

---

## 3. Response Structures (`201 Created`)

### Manual Password (`password_generated: false`)
Plaintext `password` is **omitted** from the response and credential email is **not** sent.
```json
{
  "id": 42,
  "user_id": 42,
  "username": "student1",
  "email": "student1@example.com",
  "first_name": "Asha",
  "last_name": "Rao",
  "role": "student",
  "institute_id": 1,
  "center_id": "<center-uuid>",
  "phone": "9876543210",
  "password_generated": false
}
```

### System-Generated Password (`password_generated: true`)
Cryptographically random per-user password (`secrets.choice`, e.g. `Teacher@<8-char-token>!`) is returned **once** and emailed to `user.email`.
```json
{
  "message": "Teacher created successfully.",
  "username": "TCH-CENT-123",
  "teacher_code": "TCH-CENT-123",
  "user_id": "43",
  "center": "Main Center",
  "password_generated": true,
  "password": "<one-time-generated-password>"
}
```

> **Security:** Normal `GET /api/auth/users/` and `GET /api/auth/users/<id>/` (`UserSerializer`) never expose `password` or password hashes.

---

## 4. Validation Errors (`HTTP 400`)

| Condition | Error Payload |
| :--- | :--- |
| Mismatching `password` / `password_confirm` | `{"password_confirm": ["Passwords don't match."]}` |
| Confirmation-only (`password_confirm` without `password`) | `{"password": ["Password is required when password_confirm is provided."]}` |
| Whitespace-only `password` (e.g. `"   "`) | `{"password": ["Password cannot be blank or whitespace-only."]}` |
| Non-string `password` / `password_confirm` | `{"password": ["Password must be a string."]}` |
| Fails Django `validate_password()` | `{"password": ["<django validator message>"]}` |

Invalid individual password inputs **never** fall back to automatic generation.

---

## 5. Existing Frontend Compatibility & Follow-Up Notes
- `UsersContent.tsx`, `Users.tsx`, and `userPasswordUtils.ts` align with `password_generated: boolean`, omitted empty fields, and `POST /api/auth/users/` + `/api/timetable/superadmin/.../create/`.
- Legacy timetable clients omitting `password_confirm` remain compatible.
- **Center Admin Parity:** Both `POST /api/auth/users/` (with `role='admin'` and `center_id`) and `POST /api/timetable/superadmin/admins/create/` now establish **both** `UserInstituteMembership` (in the shared `default` DB) and `center.admins` M2M (in the active tenant DB), with cross-institute ownership enforced. Use `POST /api/timetable/superadmin/admins/create/` when `ADM-<center>-<digits>` auto-code formatting is desired.
