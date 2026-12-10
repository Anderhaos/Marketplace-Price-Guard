import { defaultPreset, extendPreset } from '@anderhaos/design-tokens';

export const preset = extendPreset(defaultPreset, 'nosale', 'NoSale', {
  dark: {
    bg:'#08080A', surface:'#171619', surfaceMuted:'#242229', surfaceElevated:'#2A2830',
    text:'#F2F1EE', textMuted:'#C5C0CA', textSubtle:'#A8A3AE',
    border:'rgba(255,255,255,0.12)', borderStrong:'rgba(255,255,255,0.20)',
    accent:'#9238D1', accentPressed:'#7C2CBA', accentText:'#D9B6FF',
    accentMuted:'rgba(146,56,209,0.20)', onAccent:'#FFFFFF'
  }
});
