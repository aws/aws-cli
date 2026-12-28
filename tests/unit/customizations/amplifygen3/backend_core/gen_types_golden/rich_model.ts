export type Json =
  | string
  | number
  | boolean
  | null
  | { [key: string]: Json | undefined }
  | Json[]

export type Database = {
  // Allows to automatically instantiate createClient with right options
  // instead of createClient<Database, { PostgrestVersion: 'XX' }>(URL, KEY)
  __InternalAmplify: {
    PostgrestVersion: "14.14"
  }
  public: {
    Tables: {
      a_t2: {
        Row: {
          email: Database["public"]["Tables"]["a_t2"]["Row"]
          organization_membership_role: number
        }
        Insert: {
          email?: never
          organization_membership_role: number
        }
        Update: {
          email?: never
          organization_membership_role?: number
        }
        Relationships: []
      }
      "apo's_t3": {
        Row: {
          "apo's": Record<string, unknown> | null
          name: Database["public"]["CompositeTypes"]["comp_1004"] | null
        }
        Insert: {
          "apo's"?: never
          name?: Database["public"]["CompositeTypes"]["comp_1004"] | null
        }
        Update: {
          "apo's"?: never
          name?: Database["public"]["CompositeTypes"]["comp_1004"] | null
        }
        Relationships: [
          {
            foreignKeyName: 'quote"d22_fkey'
            columns: ["id"]
            isOneToOne: false
            referencedRelation: "email_t4"
            referencedColumns: ["is-dashed", "email", "name"]
          },
        ]
      }
      email_t4: {
        Row: {
          a48: Record<string, unknown> | null
          organization_membership_role: undefined | null
        }
        Insert: {
          a48?: Record<string, unknown> | null
          organization_membership_role?: undefined | null
        }
        Update: {
          a48?: Record<string, unknown> | null
          organization_membership_role?: undefined | null
        }
        Relationships: [
          {
            foreignKeyName: "is-dashed_fkey"
            columns: ["a9"]
            isOneToOne: false
            referencedRelation: "a_t2"
            referencedColumns: ["is-dashed", "123"]
          },
          {
            foreignKeyName: "very_long_column_name_that_goes_on_fkey"
            columns: ["123", "id", "id"]
            isOneToOne: false
            referencedRelation: "email_t4"
            referencedColumns: ["email77", "tags", "is-dashed"]
          },
        ]
      }
    }
    Views: {
      "apo's_v5": {
        Row: {
          café: number | null
          "has space": Record<string, unknown>
          id: Record<string, unknown> | null
          'quote"d': Database["public"]["Enums"]["enum_1001"]
        }
        Insert: {
          café?: number | null
          "has space"?: never
          id?: Record<string, unknown> | null
          'quote"d'?: never
        }
        Update: {
          café?: number | null
          "has space"?: never
          id?: Record<string, unknown> | null
          'quote"d'?: never
        }
        Relationships: []
      }
    }
    Functions: {
      search: {
        Args: never
        Returns: {
          a48: Record<string, unknown> | null
          organization_membership_role: undefined | null
        }
        SetofOptions: {
          from: "*"
          to: "email_t4"
          isOneToOne: true
          isSetofReturn: true
        }
      }
    }
    Enums: {
      enum_1001: "漢字テキスト0"
      enum_1002:
        | "a0"
        | "漢字テキスト1"
        | "漢字テキスト2"
        | "AWAY_FROM_KEYBOARD_FOR_A_LONG_TIME3"
        | 'b"c4'
    }
    CompositeTypes: {
      comp_1003: {
        café: number | null
        café: number | null
        x: number | null
        x: string | null
      }
      comp_1004: {
        x: number | null
      }
    }
  }
}

type DatabaseWithoutInternals = Omit<Database, "__InternalAmplify">

type DefaultSchema = DatabaseWithoutInternals[Extract<keyof Database, "public">]

export type Tables<
  DefaultSchemaTableNameOrOptions extends
    | keyof (DefaultSchema["Tables"] & DefaultSchema["Views"])
    | { schema: keyof DatabaseWithoutInternals },
  TableName extends DefaultSchemaTableNameOrOptions extends {
    schema: keyof DatabaseWithoutInternals
  }
    ? keyof (DatabaseWithoutInternals[DefaultSchemaTableNameOrOptions["schema"]]["Tables"] &
        DatabaseWithoutInternals[DefaultSchemaTableNameOrOptions["schema"]]["Views"])
    : never = never,
> = DefaultSchemaTableNameOrOptions extends {
  schema: keyof DatabaseWithoutInternals
}
  ? (DatabaseWithoutInternals[DefaultSchemaTableNameOrOptions["schema"]]["Tables"] &
      DatabaseWithoutInternals[DefaultSchemaTableNameOrOptions["schema"]]["Views"])[TableName] extends {
      Row: infer R
    }
    ? R
    : never
  : DefaultSchemaTableNameOrOptions extends keyof (DefaultSchema["Tables"] &
        DefaultSchema["Views"])
    ? (DefaultSchema["Tables"] &
        DefaultSchema["Views"])[DefaultSchemaTableNameOrOptions] extends {
        Row: infer R
      }
      ? R
      : never
    : never

export type TablesInsert<
  DefaultSchemaTableNameOrOptions extends
    | keyof DefaultSchema["Tables"]
    | { schema: keyof DatabaseWithoutInternals },
  TableName extends DefaultSchemaTableNameOrOptions extends {
    schema: keyof DatabaseWithoutInternals
  }
    ? keyof DatabaseWithoutInternals[DefaultSchemaTableNameOrOptions["schema"]]["Tables"]
    : never = never,
> = DefaultSchemaTableNameOrOptions extends {
  schema: keyof DatabaseWithoutInternals
}
  ? DatabaseWithoutInternals[DefaultSchemaTableNameOrOptions["schema"]]["Tables"][TableName] extends {
      Insert: infer I
    }
    ? I
    : never
  : DefaultSchemaTableNameOrOptions extends keyof DefaultSchema["Tables"]
    ? DefaultSchema["Tables"][DefaultSchemaTableNameOrOptions] extends {
        Insert: infer I
      }
      ? I
      : never
    : never

export type TablesUpdate<
  DefaultSchemaTableNameOrOptions extends
    | keyof DefaultSchema["Tables"]
    | { schema: keyof DatabaseWithoutInternals },
  TableName extends DefaultSchemaTableNameOrOptions extends {
    schema: keyof DatabaseWithoutInternals
  }
    ? keyof DatabaseWithoutInternals[DefaultSchemaTableNameOrOptions["schema"]]["Tables"]
    : never = never,
> = DefaultSchemaTableNameOrOptions extends {
  schema: keyof DatabaseWithoutInternals
}
  ? DatabaseWithoutInternals[DefaultSchemaTableNameOrOptions["schema"]]["Tables"][TableName] extends {
      Update: infer U
    }
    ? U
    : never
  : DefaultSchemaTableNameOrOptions extends keyof DefaultSchema["Tables"]
    ? DefaultSchema["Tables"][DefaultSchemaTableNameOrOptions] extends {
        Update: infer U
      }
      ? U
      : never
    : never

export type Enums<
  DefaultSchemaEnumNameOrOptions extends
    | keyof DefaultSchema["Enums"]
    | { schema: keyof DatabaseWithoutInternals },
  EnumName extends DefaultSchemaEnumNameOrOptions extends {
    schema: keyof DatabaseWithoutInternals
  }
    ? keyof DatabaseWithoutInternals[DefaultSchemaEnumNameOrOptions["schema"]]["Enums"]
    : never = never,
> = DefaultSchemaEnumNameOrOptions extends {
  schema: keyof DatabaseWithoutInternals
}
  ? DatabaseWithoutInternals[DefaultSchemaEnumNameOrOptions["schema"]]["Enums"][EnumName]
  : DefaultSchemaEnumNameOrOptions extends keyof DefaultSchema["Enums"]
    ? DefaultSchema["Enums"][DefaultSchemaEnumNameOrOptions]
    : never

export type CompositeTypes<
  PublicCompositeTypeNameOrOptions extends
    | keyof DefaultSchema["CompositeTypes"]
    | { schema: keyof DatabaseWithoutInternals },
  CompositeTypeName extends PublicCompositeTypeNameOrOptions extends {
    schema: keyof DatabaseWithoutInternals
  }
    ? keyof DatabaseWithoutInternals[PublicCompositeTypeNameOrOptions["schema"]]["CompositeTypes"]
    : never = never,
> = PublicCompositeTypeNameOrOptions extends {
  schema: keyof DatabaseWithoutInternals
}
  ? DatabaseWithoutInternals[PublicCompositeTypeNameOrOptions["schema"]]["CompositeTypes"][CompositeTypeName]
  : PublicCompositeTypeNameOrOptions extends keyof DefaultSchema["CompositeTypes"]
    ? DefaultSchema["CompositeTypes"][PublicCompositeTypeNameOrOptions]
    : never

export const Constants = {
  public: {
    Enums: {
      enum_1001: ["漢字テキスト0"],
      enum_1002: [
        "a0",
        "漢字テキスト1",
        "漢字テキスト2",
        "AWAY_FROM_KEYBOARD_FOR_A_LONG_TIME3",
        'b"c4',
      ],
    },
  },
} as const
