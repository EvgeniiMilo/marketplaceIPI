package auth_test

import (
	"testing"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/falsefeelings/internal/auth"
)

func TestPasswordHashingAndVerification(t *testing.T) {
	hash, err := auth.HashPassword("SuperSecret2026!")
	require.NoError(t, err)
	assert.NotEqual(t, "SuperSecret2026!", hash)

	ok, err := auth.VerifyPassword("SuperSecret2026!", hash)
	require.NoError(t, err)
	assert.True(t, ok)

	wrong, err := auth.VerifyPassword("WrongPassword", hash)
	require.NoError(t, err)
	assert.False(t, wrong)
}

func TestTokenGenerationAndSHA256Hashing(t *testing.T) {
	t1, err := auth.NewToken()
	require.NoError(t, err)
	t2, err := auth.NewToken()
	require.NoError(t, err)

	assert.NotEmpty(t, t1)
	assert.NotEqual(t, t1, t2)

	h1 := auth.HashToToken(t1)
	h2 := auth.HashToToken(t1)
	assert.Len(t, h1, 64)
	assert.Equal(t, h1, h2)
	assert.NotEqual(t, t1, h1)
}
